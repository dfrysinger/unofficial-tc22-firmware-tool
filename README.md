# Unofficial TC22 Firmware Tool

Build custom Geeboon `.gbn` themes and update a Geeboon TC22 from macOS, Linux, or Windows. This is a community tool, not made or supported by Geeboon. Themes can change the 320 × 240 background and the work, sleep, shutdown, and information text colors. (The theme file has a fifth "warning" color slot, but no known firmware draws with it.)

| Tool | macOS | Windows | Linux |
| --- | --- | --- | --- |
| `tc22_theme.py`: build and inspect themes | Tested | Portable Python; not validated here | Portable Python; not validated here |
| `tc22_editor.py`: customize, preview, transfer | Tested on a TC22 | Tested on a TC22; the guided File Explorer fallback is also tested | Tested on a TC22 (Debian 12) |
| `tc22_flash.py`: live firmware and theme transfer | Tested on a TC22 | Tested on a TC22 | Tested on a TC22 (Debian 12) |
| `tc22_replay_image.py`: offline capture replay | Tested | Portable Python; not validated here | Portable Python; not validated here |

The Windows File Explorer transfer was also verified on the same station, using a stock `.bin` and a custom `.gbn`. The TC22/HC24 firmware family is recognized by the theme tool, but hardware testing was on a **TC22 only**.

## Quick start (macOS)

1. Download stock firmware (see [Requirements](#requirements)). There is no need to unzip it.
2. Double-click **`Make Mac App.command`** once. It builds **Unofficial TC22 Firmware Tool.app** in this folder on your own Mac, so there is nothing to download or trust. It needs Apple's Command Line Tools (`xcode-select --install`). If macOS blocks the script, Control-click it and choose **Open**. (Built it before the app had an icon? Run it again to pick the icon up.)
3. In System Settings → Privacy & Security → **Full Disk Access**, click **+**, choose **Unofficial TC22 Firmware Tool**, and turn it on. macOS only lets an app write straight to a USB disk with this permission, even after you enter your password. Updating the project with `git pull` keeps the permission; rebuilding the app or moving the folder needs it granted again.
4. Open **Unofficial TC22 Firmware Tool**. The first launch sets up Python (a minute or two, with a progress bar), then shows **Drop the firmware here**.
5. Drop the firmware zip as you downloaded it, the `.bin` inside it, or a `.gbn` theme. The editor checks it and opens the customizer, with a live preview drawn by that firmware's own renderer. Customizing is optional.
6. Plug the station's front USB-C port into the Mac and wait for `USB ON`. **Send to station** lights up once exactly one station is ready. Click it; the button shows each step, and macOS asks for your password before writing. **Save firmware** writes the `.gbn` instead, for Windows or later.
7. Watch the station's screen; the Mac only delivers the file:

| On the station | Meaning |
| --- | --- |
| A counter climbing, such as `BIN 0 → 180` | Installing. Leave it plugged in. |
| `UPDATA SUCCESS! Please unplug USB` | Installed. Unplug it, then check **About → AppVER** and your theme. |
| Still `USB ON` after a minute, with no counter | It didn't take the file. Unplug, reconnect, and send again. |
| Any error message | The install failed. Reconnect and send stock firmware to recover. |

Quit the app to stop the editor. It reopens the last firmware you chose. Without the app, `TC22 Theme Editor.command` runs the same editor in your browser from Terminal (then Terminal needs Full Disk Access to send).

## Quick start (Windows)

1. Download **Unofficial TC22 Firmware Tool for Windows.zip**, right-click it, and choose **Extract All**. Open the extracted folder rather than running the app inside the zip.
2. Open **Unofficial TC22 Firmware Tool.exe**. The download contains only the app plus a **Support** folder; the files inside Support are internal and do not need to be opened. Windows may show **Windows protected your PC** because the app is not yet code-signed; choose **More info → Run anyway** only if you downloaded it from this repository.
3. The first launch creates a private Python environment under `%LOCALAPPDATA%\TC22 Firmware Tool\Python` and installs the editor packages, so it can take a minute. WebView2 data and preview cache also stay under that Local App Data folder rather than appearing beside the app. Keep the loading window open.
4. Load a firmware zip, `.bin`, or `.gbn`, then customize, save, or send it exactly as described in the macOS steps above. **Send to station** keeps the app at normal user rights and asks for administrator permission only for the raw-device write.
5. Close the app to stop its private editor server.

To build the downloadable zip from a source checkout, double-click **`Make Windows Release.cmd`**. This requires the [.NET 8 SDK or newer](https://dotnet.microsoft.com/download). **`Make Windows App.cmd`** remains the faster development build and leaves the executable beside the source files.

The Windows app, direct raw-sector transfer, native file picker and Save As flow, startup-error display, and process cleanup were tested on this Windows machine. The raw transfer completed on a real TC22 with `UPDATA SUCCESS!`, a normal reboot, and the expected 1.31 theme.

**Linux:** run `./tc22-firmware-tool.sh --install` once to add **Unofficial TC22 Firmware Tool** to your applications menu, then open it from there. (Installed before the app had an icon? Run `--install` again.) The first run sets up Python in `.venv` (on Debian or Ubuntu this needs `sudo apt install python3-venv`); the editor then opens in your browser. Close its terminal window to quit.

The Linux editor finds the station by its USB identity, unmounts it, and writes the same sectors in the same order as macOS, straight to the device (`O_DIRECT`). Your desktop asks for your password (polkit). Without `pkexec`, save the file and run `sudo python3 tc22_flash.py --write file.gbn`. This was tested on a real station from Debian 12 (Xfce, in a UTM virtual machine with the station passed through over USB).

On Windows, **Send to station** validates the exact Geeboon USB device, asks Windows for administrator permission, locks and dismounts the `GEEBOON-MSD` drive, and writes the same sectors in the same order as macOS and Linux straight to the disk. If you can't give administrator permission, or the send fails before writing, the result offers **Copy it by hand instead**: the editor stages `GEEBOON.GBN` locally and opens it and the station drive in File Explorer for you to drag across. That manual transfer is also tested on a TC22 and completed with `UPDATA SUCCESS!`.

## Requirements

- Python 3.9 or newer (the one macOS ships works). Pillow is needed only when replacing or extracting a background image; the editor also needs `unicorn`, which the launcher installs.
- To build the local desktop wrapper: Apple's Command Line Tools on macOS, or the .NET 8 SDK or newer on Windows. The built Windows app is self-contained but still uses the project's Python environment for the editor.
- For direct macOS updates: administrator authorization and a data-capable USB cable. A **USB-A–to–USB-C** cable worked on our station when USB-C–to–USB-C cables did not.
- Stock firmware from the [Geeboon TC22 download page](https://geeboon.com/en/sys-pd/63.html). Extract the `.bin` from its archive. The verified 1.28 and 1.31 files are also listed in the [community firmware archive](https://github.com/pwunkz14/Geeboon-HC24-TC22-TA305-HA310-firmware).

The repository does not include vendor firmware, generated firmware packages, or USB captures. The live updater has the small filesystem metadata template it needs built in.

Download the repository ZIP from GitHub or clone it:

```sh
git clone https://github.com/dfrysinger/unofficial-tc22-firmware-tool.git
cd unofficial-tc22-firmware-tool
```

| Verified firmware | Bytes | SHA-256 of extracted `.bin` |
| --- | ---: | --- |
| TC22/HC24 1.31 | 411,392 | `e60e63c8ac591063883c2eb3dd6ec8de7eee5936072f7dcebc7914a31b1bf18f` |
| TC22/HC24 1.28 | 369,152 | `d32587afc1933f8d40611ce8b76ea0dbeda20cd246104a4bfae17553427e6b15` |

Older stock builds from the community archive are accepted as **theme and preview bases**. The live updater sends themes built on any of them, but installs only the two stock `.bin` files above directly. Only 1.31-based themes have been installed on hardware so far.

| Older stock firmware | Bytes | SHA-256 of extracted `.bin` |
| --- | ---: | --- |
| TC22 1.22 | 369,152 | `4333314ae0782b490f7a1c8accad8e67848e53f93a44b02b922aeeba1018276d` |
| TC22/HC24 1.23 | 369,152 | `c04d60b386bff6a84c4d4240b37c4832be5d87b7c5f1443f198e3c1c81a3100f` |
| TC22 1.25 (HC24 build 20250337) | 369,152 | `d98292fce9571bb444a2e3726e06f5ef336c071c6500077b1c242fb8a0ac57d8` |
| TC22/HC24 1.25 | 369,152 | `4c489f2cfe0481a051f59283252e9c6e71636414adf568603d5d859607e0be4e` |
| TC22/HC24 1.27 | 369,152 | `f04048bea38b15d8f14f1a62c56694bc2e85a7bdedbec43afc6d2e36bb6259dd` |

Check the download contents rather than relying on the page label: the Geeboon link labeled 1.32 served a 1.31 archive when tested. A TA305/HA310 image is for a different model.

## Build a theme

Run these commands from the repository directory. For an image replacement on macOS or Linux:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install Pillow
.venv/bin/python tc22_theme.py build \
  HC24_TC22_1.31RELEASE_MAINLANG.bin my-theme.gbn \
  --image background.png --work 00FFFF --sleep 80FF00 \
  --shutdown 00FF80 --info C8A2C8
.venv/bin/python tc22_theme.py inspect my-theme.gbn --extract preview.png
```

On Windows, create the environment with `py -3 -m venv .venv` and use `.\.venv\Scripts\python.exe` in place of `.venv/bin/python`. The image must already be 320 × 240. Color options accept six-digit RGB hex; the station displays the closest RGB565 values. Omitted options preserve the source values. Colors-only editing and inspection without `--extract` can run without Pillow. An existing recognized `.gbn` can also be used as a theme base.

**A `.gbn` contains the entire base firmware**, so sending one installs that firmware version along with the theme. The live theme path accepts a theme built on any recognized base. It also accepts an unlisted build if the preview's checks find a TC22/HC24 renderer in it; that check needs `unicorn` and takes up to 20 seconds.

## Preview the firmware UI

The [Quick start](#quick-start-macos) launcher runs the editor. To start it from a terminal instead, optionally with a firmware file:

```sh
.venv/bin/python -m pip install unicorn Pillow
.venv/bin/python tc22_editor.py [HC24_TC22_1.31RELEASE_MAINLANG.bin] [--no-browser]
```

It serves <http://127.0.0.1:8765/> and opens it. The editor previews the firmware's own rendering of the Work, Sleep, Shutdown, Scalding (1.28 and later), No tool, and Error screens, and updates as you edit:

- **Themes:** a scrolling row of themes, each pictured as the firmware draws it. It starts with Midnight, Ember, Blueprint, Forest, Synthwave, Mono and Paper, which are yours to change or delete (the gallery has them all if you want one back), and Stock, the firmware's own, which stays as it is. Click a theme to use it (if you've changed the current theme, it first asks whether to update it, save it as a new theme, or not save). **+** beside the heading starts a new theme on a blank canvas: the firmware's text colors on black, with no picture. Once you change something, the card you started from shows **Save** to keep the changes in it, and **Save new** appears beside the heading to keep them as a new theme instead. Double-click a name to rename, and click the ✕ on a card twice to delete it (on the theme you're changing, the ✕ throws your changes away). Share images you open are added here too.
- **Surprise me (the station's knob):** click the knob on the pictured station for a random theme: a background, sometimes a pattern, and text colors that go together, with each text color pushed just far enough to read clearly against the background. The knob turns and earlier themes run past on the screen while the new one is drawn. A hint points it out for a moment when the editor opens, and again whenever you hover over the knob. Click again for another; if you've changed the current theme, it asks first.
- **Theme gallery:** the grid button beside the Themes heading shows themes other people made, from the [`themes/`](themes/) folder of this repository; pick one to add it to your library and use it. This is the only time the editor goes online: opening the gallery asks GitHub for the list and downloads the pictures. To add yours, use **Share theme** and follow [themes/README.md](themes/README.md). Each submission is checked automatically (`check_themes.py`) and reviewed before it's merged.
- **Text colors:** four labeled pickers. The theme's fifth "warning" slot is left at the base value, because no known firmware draws with it.
- **Readability check:** each text color is measured against the background behind it on every screen. Colors that are hard to read are listed and marked on their screens; **Fix** picks the nearest darker or lighter version that reads clearly. When no version can (the photo is light in places and dark in others behind that text), the button is **Darken photo** instead.
- **Match photo** (under the text colors, with a photo background): text colors taken from the photo's own colors, as the station shows it with its filters: a soft tint for Work and Subtext, its most vivid colors for Sleep and Shutdown, each adjusted to read clearly against what's behind it. Press it again for another mix.
- **Photo background:** your own picture or the firmware's. **Fit** keeps the whole image and pads with black, **Fill** covers the screen and crops the edges, and **Stretch** resizes to exactly 320 × 240; or set the size, position, opacity and tiling yourself. Black shows around and through it. Large images the browser can open are resized locally first; if the browser cannot open a large photo, try saving it as JPEG or PNG.
- **Photo filters:** **Blur**, **Pixels** (big square pixels, that many screen pixels across), **Darken**, and **Duotone** (the picture redrawn from a color for its dark parts to a color for its light parts), applied to the placed photo in that order.
- **Grain:** film grain over the whole background, photo or color, under the firmware's text.
- **Color background:** solid, linear gradient, or radial gradient. Gradients use color stops (click the line to add one, drag to move, click to recolor or delete), an angle dial for linear, and a center for radial. The solid color is the gradient's left color. Gradients are dithered so the display's 16-bit color does not band.
- **Pattern and overlay picture:** a pattern (grid, dots, diagonal, lines, checker, crosshatch, waves, plus, rings or spiral) in any color, line weight and angle, blended with the background beneath it (Normal, Screen, Multiply, Overlay, Soft light or Difference), optionally in perspective (**Perspective** lays it on a floor, a ceiling or both, receding to a horizon with fog toward it; tilt past straight ahead to look up), and a picture such as a logo, placed like the photo. Both are drawn into the background, under the firmware's text. **Gradient** (under the pattern's color) fades the pattern from its color to a second one across the screen, at any angle; on a perspective floor, 180° runs from the horizon to the front.
- **Number fields:** drag sideways on a field to change it (Shift for faster), or click to type, with a slider underneath.

Your firmware choice, settings, photo, and open tab are saved in the browser and restored on refresh. **Send to station** (bottom left, with the station's status beside it) builds a `.gbn` from the previewed settings and runs the validated live writer with the required authorization: the password dialog on macOS and Linux, the administrator permission prompt on Windows. If a send doesn't work, the result offers to save the firmware file instead, and on Windows it can also offer a manual File Explorer copy. The editor checks for the station every two seconds without writing.

**Share theme** (bottom right) saves a PNG of the theme on the station, with all six screens as the firmware draws them, to post or send. The theme itself (colors, background, pattern and pictures, but no firmware, so it works with any firmware version the editor loads) is stored inside the picture, and that picture is the theme file: dropping it onto the editor, **Open theme…** (⌘O on a Mac, Ctrl+O elsewhere), or opening it with the Mac or Windows app adds it to the theme library and uses it. Sites that re-encode pictures strip the theme, so share the file itself. Because a share image is a picture first, double-clicking it still opens your picture viewer; the app is offered under **Open With** instead. Double-clicking a `.gbn` opens it in the app; `.zip` and `.bin` firmware downloads are also offered under **Open With** without taking over those file types. On a Mac, an app built before this needs **Make Mac App.command** run again to learn the file types; the Mac app's **File › Open…** opens share images and firmware too.

The **⋯** menu at the top right holds the rest: **Open theme…**, **Save firmware file…** (the same `.gbn` Send to station would write, to send later or by hand), and **Reset to Stock** (the firmware's own look).

This optional tool executes the **firmware's own display renderer** and packages its output in a standalone HTML file. The browser controls switch between Work, Sleep, Shutdown, Scalding (1.28 and later), No tool, and Error (the over-current fault screen). No iron, USB access, or web server is needed.

```sh
.venv/bin/python -m pip install unicorn Pillow
.venv/bin/python tc22_preview.py \
  HC24_TC22_1.31RELEASE_MAINLANG.bin preview.html \
  --compare my-theme.gbn --temperature 300 --target 320
```

Open `preview.html` in a browser. Omit `--compare` to show just one firmware or theme. `--temperature` and `--target` are simulated temperatures in Celsius. The expected layout is drawn by the firmware, but the preview supplies a fixed tool/settings profile and does not emulate clicking the station's physical controls or running its heating logic. The preview finds the renderer's addresses in each build by instruction patterns, each of which must match exactly once, then confirms every input changes the rendered screen. A build that fails any check is refused rather than guessed at.

## Flash from macOS

1. Check your model and current **About → AppVER**. Connect the front USB-C port to the Mac, and wait for `USB ON` on the station and `GEEBOON-MSD` on the Mac. Only connect one Geeboon update device.
2. Run the non-writing probe. The second command additionally reads the disk and checks its clean layout; it does not unmount or write.

   ```sh
   python3 tc22_flash.py
   sudo python3 tc22_flash.py --read-media
   ```

3. Use **one** of the following commands. If Python is not on `sudo`'s path, replace `python3` with the absolute path printed by `command -v python3`.

   ```sh
   # Upgrade from 1.28 to verified stock 1.31
   sudo python3 tc22_flash.py --write --installed-version 1.28 \
     HC24_TC22_1.31RELEASE_MAINLANG.bin

   # Reinstall verified stock 1.31 when already running 1.31
   sudo python3 tc22_flash.py --write --installed-version 1.31 \
     HC24_TC22_1.31RELEASE_MAINLANG.bin

   # Apply a theme (it carries its own base firmware; AppVER isn't needed)
   sudo python3 tc22_flash.py --write my-theme.gbn

   # Explicitly downgrade from 1.31 to the verified stock 1.28 file
   sudo python3 tc22_flash.py --write --allow-downgrade \
     --installed-version 1.31 "TC24_TC22_1.28 20260509.bin"
   ```

4. Wait for the station itself to display **`UPDATA SUCCESS!`** and ask you to unplug USB. After reboot, check **About → AppVER**. For a theme, also check the background and at least one changed color. A successful Mac return code or a USB detach alone does not verify that the station installed the package.

For the tested 1.28-to-1.31 upgrade, the updater automatically starts data at sector 40. The other tested paths start at sector 52.

## Transfer from Windows

The editor's **Send to station** writes the station's disk directly, replaying the sector writes of a captured File Explorer transfer, as on macOS and Linux. It does not copy a file: an earlier version that wrote `GEEBOON.GBN` as a file let Windows choose the write order, and the station stalled partway through an update (see `docs/windows-support-evidence.md`).

To copy by hand instead (the hardware-proven path, needing no administrator rights):

1. Open **Unofficial TC22 Firmware Tool.exe** and load the stock firmware zip, `.bin`, or an existing `.gbn`. The internal `Support\start-editor.cmd` bootstrap can start the browser fallback for development troubleshooting.
2. Connect the station's front USB-C port and wait for `USB ON`.
3. Use **Copy it by hand instead** when the editor offers it, or **Save firmware**. The editor's version validates the USB device, stages the generated `GEEBOON.GBN` locally, selects it in one File Explorer window, and opens the verified `GEEBOON-MSD` drive in another.
4. Drag `GEEBOON.GBN` into the `GEEBOON-MSD` window. Do not reconnect or retry while the station is showing progress.
5. Wait for `UPDATA SUCCESS! Please unplug USB`, unplug it, and verify the theme and **About → AppVER** after reboot.

Start a fresh update session if the station drive already contains a `.bin` or `.gbn`.

## Troubleshooting and limits

- **No `USB ON` or disk:** Try the station's front port and a known data-capable USB-A–to–USB-C cable. If update mode doesn't start, try with the station's mains switch off.
- **`Operation not permitted` on `/dev/rdisk…`, even after entering your password:** macOS privacy protection. A program may open a removable disk directly only if the app it runs in has Full Disk Access: **Unofficial TC22 Firmware Tool**, or Terminal (or your terminal app) when you use the `.command` launcher or `tc22_flash.py`. Turn it on in System Settings → Privacy & Security → Full Disk Access, quit and reopen that app, and try again.
- **The Mac identifies the disk but refuses to write:** Read the error. The tool rejects unexpected devices, media geometry, dirty filesystem metadata, and unknown firmware hashes. Reconnect into a clean update session before a new attempt. Don't format the drive.
- **A write fails or stops partway:** Check the station display. Leave it connected if it is showing progress. There is no automatic retry. If normal boot and USB update mode are available, the known Windows File Explorer stock transfer is an alternative. There is no tested recovery procedure here for a damaged bootloader.
- **An ordinary Mac copy finishes but nothing happens:** This occurred in testing. The raw updater sends metadata and data in the order observed in successful Windows transfers. Do not copy or raw-write an `.img` to the station.

The USB media reports **256 × 2,048-byte sectors = 512 KiB** on both Windows and macOS, despite a boot sector declaring a 4 MiB FAT span. The sector-52 layout leaves **417,792 bytes** for a contiguous package; the sector-40 layout leaves **442,368 bytes**. The latter limit was verified on a disposable image, while the largest stock file tested on hardware was **411,392 bytes**. The live writer has a firmware allowlist; fitting the media does not establish hardware compatibility.

## Offline replay (development)

`tc22_replay_image.py` is a separate tool for inspecting transfer layouts on disposable images. It starts from a synthetic clean 512 KiB image unless you supply a local readback with `--base-image`. It writes a new local `.img` and never opens a raw device. Its generated theme layout is an offline experiment; the live updater uses metadata from a successful Windows GBN transfer.

```sh
python3 tc22_replay_image.py HC24_TC22_1.31RELEASE_MAINLANG.bin stock-replay.img
python3 tc22_replay_image.py my-theme.gbn theme-replay.img --installed-version 1.31
```

Run `python3 -m unittest -v` for the offline tests. They require no firmware downloads, connected station, Pillow, or administrator authorization.
