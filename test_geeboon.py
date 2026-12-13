import contextlib
import io
import json
import math
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tc22_flash as flash
import tc22_windows as windows


def _no_real_authopen(*args, **kwargs):
    raise AssertionError("tests must never open a real disk through authopen")


flash.authopen = _no_real_authopen
import tc22_layout as layout
import tc22_replay_image as replay
from tc22_layout import clean_image


def editor_image():
    from PIL import Image
    return Image


class LayoutTests(unittest.TestCase):
    def test_public_replay_cli_needs_no_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            package = folder / "test.bin"
            package.write_bytes(bytes([0xA5]) * replay.FIRMWARE_SIZE)
            output = folder / "replay.img"
            subprocess.run(
                [sys.executable, str(Path(replay.__file__)), str(package), str(output)],
                check=True, capture_output=True,
            )
            data = output.read_bytes()
            self.assertEqual(len(data), replay.IMAGE_SIZE)
            self.assertEqual(
                data[52 * replay.SECTOR:52 * replay.SECTOR + replay.FIRMWARE_SIZE],
                package.read_bytes(),
            )

    def test_stock_and_alternate_layout(self):
        image = clean_image()
        package = bytes([0xA5]) * replay.FIRMWARE_SIZE
        for alternate, start in ((False, 52), (True, 40)):
            with self.subTest(start=start):
                plan = flash.prepare(image, package, alternate_layout=alternate)
                self.assertEqual(plan[4][0], start)
                self.assertEqual(b"".join(data for _, data in plan[4:-2]), package + bytes(256))
                self.assertTrue(all(lba * replay.SECTOR + len(data) <= len(image) for lba, data in plan))

    def test_theme_uses_gbn_directory_template(self):
        package = bytes([0xA5]) * (replay.FIRMWARE_SIZE + flash.HEADER_SIZE)
        plan = flash.prepare(clean_image(), package, theme=True)
        self.assertIn(b"BLACK-~1GBN", plan[1][1])
        self.assertEqual(b"".join(data for _, data in plan[4:-2]), package + bytes(256))

    def test_unexpected_media_metadata_is_rejected(self):
        image = bytearray(clean_image())
        struct.pack_into("<I", image, 28 * replay.SECTOR + 28, 20)
        with self.assertRaisesRegex(ValueError, "base directory metadata"):
            flash.prepare(image)

    def test_live_fat_rejects_allocation_outside_reported_media(self):
        image = bytearray(clean_image())
        fat = bytearray(layout.CLEAN_FAT)
        replay.set_fat12_entry(fat, 57, 0xFFF)
        image[2 * replay.SECTOR:3 * replay.SECTOR] = fat
        with self.assertRaisesRegex(ValueError, "not a supported clean snapshot"):
            flash.prepare(image)

    def test_existing_image_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "existing.img"
            target.write_bytes(b"original")
            with self.assertRaises(FileExistsError):
                replay.write_image(target, clean_image(), [])
            self.assertEqual(target.read_bytes(), b"original")

    def test_failed_publish_does_not_leave_output(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "failed.img"
            with patch.object(replay.os, "fsync", side_effect=OSError("simulated I/O error")):
                with self.assertRaises(OSError):
                    replay.write_image(target, clean_image(), [])
            self.assertEqual(list(target.parent.iterdir()), [])


class DeviceTests(unittest.TestCase):
    def test_stock_cli_selects_hardware_verified_layout_for_appver(self):
        image = clean_image()
        package = bytes(replay.FIRMWARE_SIZE)
        for version, start in (("1.28", 40), ("1.31", 52)):
            argv = ["tc22_flash.py", "--write", "--installed-version", version, "stock.bin"]
            with (
                self.subTest(version=version),
                patch.object(sys, "argv", argv),
                patch.object(flash, "read_regular", return_value=package),
                patch.object(flash, "digest", return_value=replay.REFERENCE_SHA256),
                patch.object(flash, "identify", return_value=(("disk9", 1), {})), patch.object(flash.sys, "platform", "darwin"), patch.object(flash.os, "geteuid", return_value=0, create=True),
                patch.object(flash, "check_mounted"),
                patch.object(flash, "open_media", return_value=123),
                patch.object(flash, "snapshot", return_value=image),
                patch.object(flash.os, "close"),
                patch.object(flash, "flash") as writer,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                flash.main()
                writer.assert_called_once()
                self.assertEqual(writer.call_args.args[2][4][0], start)

    def test_theme_plan_replays_the_captured_transfer_at_131_size(self):
        package = bytes(range(256)) * ((replay.FIRMWARE_SIZE + 2048) // 256)
        data_writes = replay.SEQUENCE[4:10] + ((244, 20480),)
        padded = package.ljust(sum(length for _, length in data_writes), b"\0")
        captured = (layout.GBN_METADATA[:4]
                    + [(lba, padded[(lba - 52) * replay.SECTOR:(lba - 52) * replay.SECTOR + length])
                       for lba, length in data_writes]
                    + layout.GBN_METADATA[-2:])
        self.assertEqual(flash.theme_plan(package), [(lba, bytes(data)) for lba, data in captured])

    def test_theme_plan_resizes_for_smaller_builds(self):
        package = bytes(371200)  # a theme built on a 369,152-byte firmware
        plan = flash.theme_plan(package)
        self.assertEqual([lba for lba, _ in plan][4:-2], [52, 84, 116, 148, 180, 212])
        fat = plan[2][1]
        chain = [replay.fat12_entry(fat, cluster) for cluster in range(6, 57)]
        self.assertEqual(chain[:45], list(range(7, 52)))
        self.assertEqual(chain[45], 0xFFF)
        self.assertEqual(set(chain[46:]), {0})
        entry = next(i for i in range(0, 4096, 32) if plan[1][1][i:i + 11] == flash.THEME_ENTRY)
        self.assertEqual(struct.unpack_from("<I", plan[1][1], entry + 28)[0], len(package))
        with self.assertRaisesRegex(ValueError, "at most 417,792"):
            flash.theme_plan(bytes(417793))

    def test_theme_cli_needs_no_appver_only_a_recognized_model(self):
        image = clean_image()
        for version, ok in (("1.22", True), (None, False)):
            argv = ["tc22_flash.py", "--write", "theme.gbn"]
            with (
                self.subTest(version=version),
                patch.object(sys, "argv", argv),
                patch.object(flash, "read_regular", return_value=bytes(371200)),
                patch.object(flash, "parse_base", return_value=(bytes(369152), version)),
                patch("tc22_preview.verify_layout", side_effect=ValueError("found 0 candidates")),
                patch.object(flash, "identify", return_value=(("disk9", 1), {})), patch.object(flash.sys, "platform", "darwin"), patch.object(flash.os, "geteuid", return_value=0, create=True),
                patch.object(flash, "check_mounted"),
                patch.object(flash, "open_media", return_value=123),
                patch.object(flash, "snapshot", return_value=image),
                patch.object(flash.os, "close"),
                patch.object(flash, "flash") as writer,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                if ok:
                    flash.main()
                    self.assertEqual(writer.call_args.args[2][4][0], 52)
                else:
                    with self.assertRaises(SystemExit):
                        flash.main()
                    writer.assert_not_called()

    def test_media_replacement_stops_before_opening(self):
        with (
            patch.object(flash, "command"),
            patch.object(flash, "identify", return_value=(("disk9", 2), {})),
            patch.object(flash, "open_media") as open_media,
        ):
            with self.assertRaisesRegex(ValueError, "identity or mount state changed"):
                flash.flash(("disk9", 1), clean_image(), [])
            open_media.assert_not_called()

    def test_short_write_is_not_retried(self):
        identity = ("disk9", 1)
        image = clean_image()
        plan = [(28, bytes(replay.SECTOR)), (29, bytes(replay.SECTOR))]
        with (
            patch.object(flash, "command"),
            patch.object(flash, "identify", return_value=(identity, {})),
            patch.object(flash, "open_media", return_value=123),
            patch.object(flash, "snapshot", return_value=image),
            patch.object(flash.os, "close"),
            patch.object(flash.os, "pwrite", return_value=1, create=True) as writer,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(ValueError, "short write 1"):
                flash.flash(identity, image, plan)
            writer.assert_called_once()


def fake_sysfs(root, name="sdb", vendor="0484", product="5722", serial="GEEBOON", size="1024", block="2048"):
    """A minimal /sys tree for one USB mass-storage disk."""
    usb = root / "devices/pci0000:00/usb1/1-2"
    scsi = usb / "1-2:1.0/host3/target3:0:0/3:0:0:0"
    scsi.mkdir(parents=True)
    for attribute, value in (("idVendor", vendor), ("idProduct", product), ("serial", serial),
                             ("busnum", "1"), ("devnum", "7")):
        (usb / attribute).write_text(value + "\n")
    disk = root / "block" / name
    (disk / "queue").mkdir(parents=True)
    (disk / "device").symlink_to(scsi)
    for attribute, value in (("size", size), ("queue/logical_block_size", block), ("removable", "1"),
                             ("ro", "0"), ("dev", "8:16")):
        (disk / attribute).write_text(value + "\n")
    return disk


def block_device(path):
    import os
    import stat
    from types import SimpleNamespace

    return SimpleNamespace(st_mode=stat.S_IFBLK | 0o660, st_rdev=os.makedev(8, 16))


@unittest.skipIf(sys.platform == "win32", "macOS disk code (os.pread)")
class AuthopenTests(unittest.TestCase):
    """macOS without root: unmount, open via authopen, then write. All faked here."""

    def run_flash(self, build_plan):
        import os

        calls = []
        with tempfile.TemporaryDirectory() as directory:
            disk = Path(directory) / "disk"
            disk.write_bytes(clean_image())

            def fake_authopen(path, flags):
                calls.append(("authopen", path, flags))
                return os.open(disk, os.O_RDWR)

            def fake_command(*args):
                calls.append(args[1:])
                return b""

            with patch.object(flash, "authopen", fake_authopen), \
                    patch.object(flash, "command", fake_command), \
                    patch.object(flash, "identify", return_value=(("disk6", 1), {})), \
                    patch.object(flash.subprocess, "run") as run:
                flash.authopen_flash(("disk6", 1), build_plan, True)
            return calls, disk.read_bytes(), [c.args[0] for c in run.call_args_list]

    def test_unmounts_then_opens_once_and_writes_the_plan(self):
        import os

        image = clean_image()
        plan = flash.prepare(image, bytes(replay.FIRMWARE_SIZE))
        seen = []
        calls, written, remounted = self.run_flash(lambda baseline: seen.append(baseline) or plan)
        expected = bytearray(image)
        for lba, data in plan:
            expected[lba * replay.SECTOR:lba * replay.SECTOR + len(data)] = data
        self.assertEqual(written, bytes(expected))
        self.assertEqual(calls[0], ("unmount", "disk6"))
        self.assertEqual(calls[1], ("authopen", "/dev/rdisk6", os.O_RDWR | os.O_EXCL))
        self.assertEqual(seen, [image])  # the baseline is read through the authopen descriptor
        self.assertEqual(remounted, [])

    def test_remounts_when_nothing_was_written(self):
        with patch.object(flash, "authopen", side_effect=ValueError("authorization was cancelled")), \
                patch.object(flash, "command", return_value=b""), \
                patch.object(flash, "identify", return_value=(("disk6", 1), {})), \
                patch.object(flash.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                flash.authopen_flash(("disk6", 1), lambda baseline: [], True)
        self.assertEqual(run.call_args_list[0].args[0], [flash.DISKUTIL, "mount", "disk6"])


@unittest.skipIf(sys.platform == "win32", "uses symlinks and Unix device numbers")
class LinuxTests(unittest.TestCase):
    def test_finds_the_station_by_usb_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_sysfs(root)
            identity, info = flash.linux_identify(root, Path("/dev"), block_device)
        self.assertEqual(identity[0], "sdb")
        self.assertEqual(info["device"], "/dev/sdb")

    def test_ignores_other_usb_disks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_sysfs(root, product="1234")
            with self.assertRaisesRegex(ValueError, "found 0"):
                flash.linux_identify(root, Path("/dev"), block_device)

    def test_rejects_unexpected_geometry_and_partitions(self):
        for change, field in (({"size": "2048"}, "size"), ({"block": "512"}, "logical_block_size")):
            with tempfile.TemporaryDirectory() as directory:
                fake_sysfs(Path(directory), **change)
                with self.assertRaisesRegex(ValueError, field):
                    flash.linux_identify(Path(directory), Path("/dev"), block_device)
        with tempfile.TemporaryDirectory() as directory:
            disk = fake_sysfs(Path(directory))
            (disk / "sdb1").mkdir()
            (disk / "sdb1/partition").write_text("1\n")
            with self.assertRaisesRegex(ValueError, "partitions"):
                flash.linux_identify(Path(directory), Path("/dev"), block_device)

    def test_reads_mount_points_from_mountinfo(self):
        import os

        with tempfile.TemporaryDirectory() as directory:
            mountinfo = Path(directory) / "mountinfo"
            mountinfo.write_text(
                "36 25 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
                "90 36 8:16 / /media/me/GEEBOON-MSD rw,nosuid - vfat /dev/sdb rw\n"
                "91 36 8:16 / /mnt/with\\040space rw - vfat /dev/sdb rw\n"
            )
            self.assertEqual(flash.linux_mounts(os.makedev(8, 16), mountinfo),
                             ["/media/me/GEEBOON-MSD", "/mnt/with space"])


def windows_discovery():
    relation = r"USBSTOR\Disk&Ven_GEEBOON&Prod_Upgrade_Tool&Rev_1.0\GEEBOON&0"
    volume = "\\\\?\\Volume{b11a3962-df7b-11f1-a3da-f42679811671}\\"
    return {
        "usb": [{
            "instanceId": r"USB\VID_0484&PID_5722\GEEBOON",
            "status": "OK",
            "relations": [relation],
        }],
        "disks": [{
            "pnpDeviceId": relation,
            "serialNumber": "GEEBOON",
            "interfaceType": "USB",
            "index": 1,
            "size": replay.IMAGE_SIZE,
            "bytesPerSector": replay.SECTOR,
            "disk": {
                "number": 1,
                "busType": "USB",
                "operationalStatus": ["Online"],
                "healthStatus": "Healthy",
                "size": replay.IMAGE_SIZE,
                "logicalSectorSize": replay.SECTOR,
                "physicalSectorSize": replay.SECTOR,
                "isBoot": False,
                "isSystem": False,
                "isReadOnly": False,
                "isOffline": False,
            },
            "partitions": [{
                "diskNumber": 1,
                "isBoot": False,
                "isSystem": False,
                "driveLetter": "E",
            }],
            "volumes": [{
                "driveLetter": "E",
                "path": volume,
                "fileSystem": "FAT",
                "fileSystemLabel": "GEEBOON-MSD",
                "driveType": "Removable",
            }],
        }],
    }


class WindowsDiscoveryTests(unittest.TestCase):
    def test_valid_discovery_binds_usb_disk_and_volume_guid(self):
        station = windows.parse_discovery(windows_discovery())
        self.assertEqual(station.disk_number, 1)
        self.assertEqual(station.drive_letter, "E")
        self.assertEqual(station.volume_path,
                         "\\\\?\\Volume{b11a3962-df7b-11f1-a3da-f42679811671}\\")

    def test_no_station_is_distinct_from_an_unsafe_station(self):
        with self.assertRaises(windows.NoStation):
            windows.parse_discovery({"usb": [], "disks": []})
        with self.assertRaisesRegex(ValueError, "exactly one Geeboon USB device"):
            data = windows_discovery()
            data["usb"].append(dict(data["usb"][0]))
            windows.parse_discovery(data)

    def test_every_identity_layer_fails_closed(self):
        mutations = {
            "USB identity": lambda data: data["usb"][0].update(instanceId="USB\\VID_0000&PID_0000\\X"),
            "USB status": lambda data: data["usb"][0].update(status="Error"),
            "USB relation": lambda data: data["usb"][0].update(relations=["USBSTOR\\OTHER"]),
            "disk serial": lambda data: data["disks"][0].update(serialNumber="OTHER"),
            "disk interface": lambda data: data["disks"][0].update(interfaceType="SATA"),
            "physical size": lambda data: data["disks"][0]["disk"].update(size=1048576),
            "logical sector": lambda data: data["disks"][0]["disk"].update(logicalSectorSize=512),
            "physical sector": lambda data: data["disks"][0]["disk"].update(physicalSectorSize=512),
            "boot disk": lambda data: data["disks"][0]["disk"].update(isBoot=True),
            "system disk": lambda data: data["disks"][0]["disk"].update(isSystem=True),
            "read-only disk": lambda data: data["disks"][0]["disk"].update(isReadOnly=True),
            "offline disk": lambda data: data["disks"][0]["disk"].update(isOffline=True),
            "partition count": lambda data: data["disks"][0].update(partitions=[]),
            "partition drive": lambda data: data["disks"][0]["partitions"][0].update(driveLetter=None),
            "volume label": lambda data: data["disks"][0]["volumes"][0].update(fileSystemLabel="OTHER"),
            "volume filesystem": lambda data: data["disks"][0]["volumes"][0].update(fileSystem="NTFS"),
            "volume type": lambda data: data["disks"][0]["volumes"][0].update(driveType="Fixed"),
            "volume path": lambda data: data["disks"][0]["volumes"][0].update(path="E:\\"),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                data = json.loads(json.dumps(windows_discovery()))
                mutate(data)
                with self.assertRaises(ValueError):
                    windows.parse_discovery(data)

    def test_no_station_script_result_skips_storage_records(self):
        with patch.object(windows.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"usb":[],"disks":[]}'
            run.return_value.stderr = ""
            with self.assertRaises(windows.NoStation):
                windows.discover()
        command = run.call_args.args[0]
        encoded = command[command.index("-EncodedCommand") + 1]
        script = windows.base64.b64decode(encoded).decode("utf-16le")
        self.assertLess(script.index("return [pscustomobject]@{ usb = @(); disks = @() }"),
                        script.index("Get-CimInstance"))
        self.assertEqual(run.call_args.kwargs["timeout"], 20)


class WindowsTransferTests(unittest.TestCase):
    def station(self):
        return windows.Station("usb", "disk", 1, "E", "volume")

    def test_station_root_uses_the_validated_volume_guid(self):
        station = windows.Station(
            "usb", "disk", 1, "E",
            "\\\\?\\Volume{b11a3962-df7b-11f1-a3da-f42679811671}\\",
        )
        self.assertEqual(str(windows._station_root(station)), station.volume_path)

    def test_prepare_stages_exact_package_and_opens_only_two_explorer_views(self):
        package = bytes(range(256)) * 16
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root = Path(station)
            (root / "READY.TXT").write_bytes(b"")
            explorer = Path(r"C:\Windows\explorer.exe")
            with (
                patch.object(windows, "discover", return_value=self.station()),
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows, "_system_explorer", return_value=explorer),
                patch.object(windows, "_open_volume") as open_volume,
                patch.object(windows.subprocess, "Popen") as launch,
            ):
                source, opened_root = windows.prepare_transfer(package, directory)
            self.assertEqual(source.read_bytes(), package)
            self.assertEqual(opened_root, root)
            self.assertEqual([call.args[0] for call in launch.call_args_list], [
                [str(explorer), f"/select,{source}"],
            ])
            open_volume.assert_called_once_with(root)
            self.assertTrue(all(call.kwargs == {"shell": False}
                                for call in launch.call_args_list))
            self.assertEqual([item.name for item in root.iterdir()], ["READY.TXT"])

    def test_station_root_is_used_only_for_reading_and_explorer(self):
        class GuardedRoot:
            def __init__(self, path):
                self.path = path

            def __fspath__(self):
                return os.fspath(self.path)

            def __str__(self):
                return str(self.path)

            def __truediv__(self, other):
                raise AssertionError(f"station mutation path requested: {other}")

        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root_path = Path(station)
            (root_path / "READY.TXT").write_bytes(b"")
            root = GuardedRoot(root_path)
            with (
                patch.object(windows, "discover", return_value=self.station()),
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows, "_open_volume"),
                patch.object(windows.subprocess, "Popen"),
            ):
                windows.prepare_transfer(b"package", directory)
            self.assertEqual([item.name for item in root_path.iterdir()], ["READY.TXT"])

    def test_prepare_runs_fixed_discovery_before_explorer(self):
        fixture = subprocess.CompletedProcess(
            ["powershell"], 0, json.dumps(windows_discovery()), ""
        )
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root = Path(station)
            explorer = Path(r"C:\Windows\explorer.exe")
            with (
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows, "_system_explorer", return_value=explorer),
                patch.object(windows.subprocess, "run", return_value=fixture) as discover,
                patch.object(windows, "_open_volume") as open_volume,
                patch.object(windows.subprocess, "Popen") as launch,
            ):
                windows.prepare_transfer(b"package", directory)
        command = discover.call_args.args[0]
        self.assertEqual(command[0], str(windows._system_powershell()))
        self.assertEqual(command[-2], "-EncodedCommand")
        self.assertEqual(windows.base64.b64decode(command[-1]).decode("utf-16le"),
                         windows.POWERSHELL_SCRIPT)
        self.assertEqual(discover.call_count, 2)
        open_volume.assert_called_once_with(root)
        self.assertEqual(launch.call_count, 1)

    def test_existing_update_file_blocks_staging_and_explorer(self):
        for name in ("OLD.BIN", "old.gbn"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory, \
                    tempfile.TemporaryDirectory() as station:
                root = Path(station)
                (root / name).write_bytes(b"old")
                with (
                    patch.object(windows, "discover", return_value=self.station()),
                    patch.object(windows, "_station_root", return_value=root),
                    patch.object(windows, "_open_volume") as open_volume,
                    patch.object(windows.subprocess, "Popen") as launch,
                ):
                    with self.assertRaisesRegex(ValueError, "already contains"):
                        windows.prepare_transfer(b"package", directory)
                launch.assert_not_called()
                open_volume.assert_not_called()
                self.assertFalse(windows.staged_path(directory).exists())

    def test_clear_staged_package_removes_only_the_owned_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            staged = windows.staged_path(folder)
            other = folder / "keep.txt"
            staged.write_bytes(b"old")
            partial = folder / windows.PARTIAL_NAME
            partial.write_bytes(b"partial")
            other.write_bytes(b"keep")
            self.assertEqual(windows.clear_staged_package(folder), staged)
            self.assertFalse(staged.exists())
            self.assertFalse(partial.exists())
            self.assertEqual(other.read_bytes(), b"keep")

    def test_locked_staged_package_is_reported_as_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            staged = windows.staged_path(directory)
            staged.write_bytes(b"old")
            with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                with self.assertRaisesRegex(ValueError, "stale.*Do not drag"):
                    windows.clear_staged_package(directory)

    def test_failed_stage_removes_partial_file_and_opens_nothing(self):
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root = Path(station)
            with (
                patch.object(windows, "discover", return_value=self.station()),
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows.os, "fsync", side_effect=OSError("disk full")),
                patch.object(windows, "_open_volume") as open_volume,
                patch.object(windows.subprocess, "Popen") as launch,
            ):
                with self.assertRaisesRegex(ValueError, "Could not stage"):
                    windows.prepare_transfer(b"package", directory)
            self.assertFalse(windows.staged_path(directory).exists())
            self.assertFalse((Path(directory) / windows.PARTIAL_NAME).exists())
            launch.assert_not_called()
            open_volume.assert_not_called()

    def test_stage_publishes_the_final_name_only_after_fsync(self):
        package = b"complete package"
        with tempfile.TemporaryDirectory() as directory:
            staged = windows.staged_path(directory)
            replace = windows.os.replace

            def publish(partial, final):
                self.assertEqual(Path(partial).read_bytes(), package)
                self.assertFalse(Path(final).exists())
                replace(partial, final)

            with patch.object(windows.os, "replace", side_effect=publish):
                partial = windows._write_partial_package(staged, package)
                self.assertFalse(staged.exists())
                windows._publish_staged_package(partial, staged)
            self.assertEqual(staged.read_bytes(), package)
            self.assertFalse((Path(directory) / windows.PARTIAL_NAME).exists())

    def test_failed_stage_cleanup_calls_remaining_partial_file_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            staged = windows.staged_path(directory)
            with (
                patch.object(windows.os, "fsync", side_effect=OSError("disk full")),
                patch.object(Path, "unlink", side_effect=PermissionError("locked")),
            ):
                with self.assertRaisesRegex(ValueError, "partial file.*stale.*Do not drag"):
                    windows._write_partial_package(staged, b"package")

    def test_final_name_appears_only_after_second_station_validation(self):
        package = b"complete package"
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root = Path(station)
            calls = 0

            def discover():
                nonlocal calls
                calls += 1
                if calls == 2:
                    self.assertFalse(windows.staged_path(directory).exists())
                    self.assertEqual(
                        (Path(directory) / windows.PARTIAL_NAME).read_bytes(),
                        package,
                    )
                return self.station()

            with (
                patch.object(windows, "discover", side_effect=discover),
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows, "_open_volume"),
                patch.object(windows.subprocess, "Popen"),
            ):
                source, _ = windows.prepare_transfer(package, directory)
            self.assertEqual(source.read_bytes(), package)

    def test_station_identity_change_removes_stage_and_opens_nothing(self):
        changed = windows.Station("usb", "other-disk", 2, "F", "other-volume")
        with tempfile.TemporaryDirectory() as directory, \
                tempfile.TemporaryDirectory() as station:
            root = Path(station)
            with (
                patch.object(windows, "discover", side_effect=[self.station(), changed]),
                patch.object(windows, "_station_root", return_value=root),
                patch.object(windows, "_open_volume") as open_volume,
                patch.object(windows.subprocess, "Popen") as launch,
            ):
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    windows.prepare_transfer(b"package", directory)
            self.assertFalse(windows.staged_path(directory).exists())
            launch.assert_not_called()
            open_volume.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "uses Windows drive semantics")
    def test_staging_folder_cannot_be_on_the_station_drive(self):
        path = Path(r"E:\tc22-transfer-test")
        with self.assertRaisesRegex(ValueError, "temporary folder points at the station"):
            windows._ensure_staging_directory(path, self.station())
        self.assertFalse(path.exists())

    def test_new_staging_path_is_unique_and_not_created_until_needed(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(windows, "_system_temp_directory", return_value=Path(directory)):
            first = windows.new_staging_path()
            second = windows.new_staging_path()
            self.assertNotEqual(first, second)
            self.assertFalse(first.exists())
            first.mkdir()
            windows.cleanup_staging_directory(first)
            self.assertFalse(first.exists())

    def test_discovery_and_transfer_source_have_no_station_writer(self):
        source = Path(windows.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "send_package", "POWERSHELL_SEND_SCRIPT", "NtCreateFile",
            "CreateRelative", "Copy-Item", "robocopy",
        ):
            self.assertNotIn(forbidden, source)
        for forbidden in (
            "Copy-Item", "Move-Item", "Remove-Item", "Set-Content",
            "Add-Content", "WriteAllBytes", "FileStream",
        ):
            self.assertNotIn(forbidden, windows.POWERSHELL_SCRIPT)
        self.assertNotIn("$env:", windows.POWERSHELL_SCRIPT)
        flash_source = Path(flash.__file__).read_text(encoding="utf-8")
        for forbidden in ("windows_copy", "CopyFileW"):
            self.assertNotIn(forbidden, flash_source)

    @unittest.skipUnless(sys.platform == "win32", "requires Windows APIs")
    def test_system_executables_ignore_spoofed_environment_paths(self):
        powershell = windows._system_powershell()
        explorer = windows._system_explorer()
        with patch.dict(os.environ, {
            "SystemRoot": r"C:\not-windows",
            "WINDIR": r"C:\not-windows",
        }):
            self.assertEqual(windows._system_powershell(), powershell)
            self.assertEqual(windows._system_explorer(), explorer)
        self.assertTrue(powershell.is_file())
        self.assertTrue(explorer.is_file())


def make_zip(files):
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class DropTests(unittest.TestCase):
    """The editor accepts Geeboon's download zip as well as the bare firmware."""

    def setUp(self):
        global editor
        try:
            import tc22_editor as editor
        except ImportError as error:  # unicorn missing on this interpreter
            self.skipTest(str(error))

    def test_a_bare_file_passes_through(self):
        self.assertEqual(editor.unpack_firmware(b"\x00" * 16, "a.bin"), (b"\x00" * 16, "a.bin"))

    @unittest.skipUnless(sys.platform == "win32", "Windows listener exclusivity")
    def test_windows_editor_listener_is_exclusive(self):
        with editor.EditorHTTPServer(
            ("127.0.0.1", 0), editor.BaseHTTPRequestHandler
        ) as server, editor.socket.socket() as other:
            other.setsockopt(editor.socket.SOL_SOCKET, editor.socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                other.bind(server.server_address)

    def test_the_download_zip_yields_its_bin(self):
        firmware = b"\x01" * 4096
        data = make_zip({
            "HC24_TC22_1.31.txt": b"release notes",
            "__MACOSX/._HC24_TC22_1.31RELEASE_MAINLANG.bin": b"resource fork",
            "HC24_TC22_1.31RELEASE_MAINLANG.bin": firmware,
        })
        self.assertEqual(
            editor.unpack_firmware(data, "HC24_TC22_1.31.zip"),
            (firmware, "HC24_TC22_1.31RELEASE_MAINLANG.bin"),
        )

    def test_a_zip_without_firmware_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no TC22/HC24 firmware inside"):
            editor.unpack_firmware(make_zip({"notes.txt": b"hi"}), "x.zip")

    def test_a_zip_with_two_firmware_files_keeps_the_one_that_loads(self):
        data = make_zip({"good.bin": b"good", "junk.bin": b"junk"})

        def fake_load(content, name):
            if content != b"good":
                raise ValueError("not firmware")
            return content, "1.31"

        with patch.object(editor, "load_package", fake_load):
            self.assertEqual(editor.unpack_firmware(data, "x.zip"), (b"good", "good.bin"))
            with self.assertRaisesRegex(ValueError, "more than one firmware"):
                editor.unpack_firmware(make_zip({"a.bin": b"good", "b.gbn": b"good"}), "x.zip")

    def test_oversized_members_are_skipped(self):
        data = make_zip({"huge.bin": b"\x00" * (editor.MAX_FIRMWARE + 1)})
        with self.assertRaisesRegex(ValueError, "no TC22/HC24 firmware inside"):
            editor.unpack_firmware(data, "x.zip")

    def test_windows_cache_uses_the_shared_local_app_data_root(self):
        root = Path(r"C:\Users\fixture\AppData\Local")
        with patch.object(editor.sys, "platform", "win32"), \
                patch.dict(editor.os.environ, {"LOCALAPPDATA": str(root)}, clear=True):
            self.assertEqual(
                editor.cache_dir(),
                root / "TC22 Firmware Tool" / "Cache",
            )

    def test_windows_cache_requires_local_app_data(self):
        with patch.object(editor.sys, "platform", "win32"), \
                patch.dict(editor.os.environ, {}, clear=True):
            with self.assertRaisesRegex(OSError, "Local App Data"):
                editor.cache_dir()

    def test_unwritable_cache_remains_a_best_effort_speedup(self):
        with tempfile.TemporaryDirectory() as directory:
            blocked = Path(directory) / "Cache"
            blocked.write_text("not a directory")
            with patch.object(editor, "cache_dir", return_value=blocked), \
                    patch.object(editor, "available_states", return_value=[0]):
                self.assertEqual(editor.cached_states(b"firmware", object()), [0])

    def test_each_system_runs_the_flasher_with_the_rights_it_needs(self):
        flasher, path = Path("/x/tc22_flash.py"), Path("/t/theme.gbn")
        with patch.object(editor.sys, "platform", "darwin"):
            self.assertEqual(editor.flasher_command(flasher, path)[1:], ["-B", str(flasher), "--write", str(path)])
        with patch.object(editor.sys, "platform", "win32"):  # the flasher elevates itself
            self.assertEqual(editor.flasher_command(flasher, path)[1:], ["-B", str(flasher), "--write", str(path)])
        with patch.object(editor.sys, "platform", "linux"), \
                patch.object(editor.shutil, "which", return_value="/usr/bin/pkexec"):
            self.assertEqual(editor.flasher_command(flasher, path)[0], "/usr/bin/pkexec")
        with patch.object(editor.sys, "platform", "linux"), \
                patch.object(editor.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "pkexec"):
                editor.flasher_command(flasher, path)

    def test_flasher_output_maps_to_send_stages(self):
        lines = {
            "Theme package embeds TC22/HC24 firmware 1.31": ("station", 0, 0),
            "Verified GEEBOON-MSD on /dev/disk6 (USB 0484:5722, 512 KiB)": ("station", 0, 0),
            "Waiting for authorization (password dialog)": ("password", 0, 0),
            "Waiting for authorization (Windows permission prompt)": ("password", 0, 0),
            "Unmounting GEEBOON-MSD": ("station", 0, 0),
            "Validated 13 ordered writes against the live media snapshot": ("writing", 0, 13),
            "Write 6/13: sector 84, 65536 bytes": ("writing", 6, 13),
            "Package SHA-256: abc": None,
        }
        for line, stage in lines.items():
            self.assertEqual(editor.send_stage(line), stage, line)

    def test_a_broken_zip_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not a readable zip"):
            editor.unpack_firmware(b"PK\x03\x04garbage", "x.zip")

    def test_windows_sends_and_offers_the_guided_transfer_as_fallback(self):
        station = windows.Station("usb", "disk", 1, "E", "volume")
        package = b"theme"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / windows.STAGED_NAME
            with (
                patch.object(editor.sys, "platform", "win32"),
                patch.object(windows, "discover", return_value=station),
                patch.object(
                    windows, "prepare_transfer",
                    return_value=(source, Path("E:\\")),
                ) as prepare,
            ):
                self.assertEqual(
                    editor.station_status(),
                    {"connected": True, "action": "send", "manual": True},
                )
                result = editor.prepare_manual_transfer(package, directory)
        self.assertTrue(result["ok"])
        self.assertTrue(result["prepared"])
        prepare.assert_called_once_with(package, directory)

    def test_browser_reports_preparation_without_claiming_delivery(self):
        page = Path(editor.__file__).with_suffix(".html").read_text(encoding="utf-8")
        self.assertIn("Open transfer folders", page)
        self.assertIn("<strong>Folders opened.</strong>", page)
        self.assertIn("The editor did not copy anything to the station.", page)
        self.assertIn("Not prepared", page)
        prepared = page.index("if (result.prepared)")
        sent = page.index("} else if (result.ok)", prepared)
        self.assertNotIn("Sent.", page[prepared:sent])
        self.assertNotIn("sentWaiting = true", page[prepared:sent])

    def test_windows_invalidates_the_old_stage_before_building_the_package(self):
        source = Path(editor.__file__).read_text(encoding="utf-8")
        handler = source[source.index("def do_POST(self):"):]
        self.assertLess(handler.index("clear_staged_package"),
                        handler.index("apply_edits"))
        reservation = handler[
            handler.index("if self.path in (\"/send\", \"/prepare\"):"):
            handler.index("payload, state = apply_edits")
        ]
        self.assertNotIn("result=None", reservation.replace(" ", ""))
        self.assertIn('previous_result = sending["result"]', handler)
        self.assertIn('sending["result"] = previous_result', handler)


GRAIN_SAMPLES = [0, 214, 37, 245, 148]  # grain_value at (0,0) (1,0) (0,1) (319,239) (17,42)


class PatternTests(unittest.TestCase):
    """The pattern overlay is baked into the theme's background, over any background."""

    def setUp(self):
        global editor
        try:
            import tc22_editor as editor
        except ImportError as error:  # unicorn missing on this interpreter
            self.skipTest(str(error))
        self.base = bytes(editor.IMAGE_END + 16)

    def test_text_layer_keeps_dark_text_and_drops_the_background(self):
        from PIL import Image
        count = 320 * 240
        # Big-endian RGB565 frames: pixel 0 is dark text (#2b2118-ish), the rest is background.
        text = struct.pack(">H", 0x2903)
        on_black = text + b"\x00\x00" * (count - 1)
        on_white = text + b"\xff\xff" * (count - 1)
        layer = Image.open(io.BytesIO(editor.matte_png(on_black, on_white)))
        self.assertEqual(layer.mode, "RGBA")
        red, green, blue, alpha = layer.getpixel((0, 0))
        self.assertEqual(alpha, 255)
        self.assertLess(max(red, green, blue), 60)  # still dark, not lost
        self.assertEqual(layer.getpixel((5, 5))[3], 0)  # background is see-through

    def edits(self, **extra):
        colors = {name: "#ffffff" for name in editor.EDITABLE_COLORS}
        return {"colors": colors, "image": None, "backgroundFill": None, "state": 0, **extra}

    def pixel(self, payload, x, y):
        offset = editor.IMAGE_OFFSET + 2 * (y * editor.SIZE[0] + x)
        return struct.unpack(">H", payload[offset:offset + 2])[0]

    def test_grid_lines_land_on_every_cell_edge(self):
        payload, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill={"kind": "solid", "color": "#000000"},
            pattern={"kind": "grid", "opacity": 100, "size": 16},
        ))
        self.assertEqual(self.pixel(payload, 0, 5), 0xFFFF)
        self.assertEqual(self.pixel(payload, 32, 7), 0xFFFF)
        self.assertEqual(self.pixel(payload, 5, 48), 0xFFFF)
        self.assertEqual(self.pixel(payload, 5, 5), 0)

    def test_opacity_blends_toward_the_pattern(self):
        payload, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill={"kind": "solid", "color": "#000000"},
            pattern={"kind": "lines", "opacity": 50, "size": 16},
        ))
        line = editor.rgb888(self.pixel(payload, 3, 0))
        self.assertTrue(all(120 <= channel <= 136 for channel in line), line)
        self.assertEqual(self.pixel(payload, 3, 1), 0)

    def test_no_pattern_leaves_the_background_alone(self):
        fill = {"kind": "linear", "stops": [{"color": "#102030", "position": 0},
                                            {"color": "#405060", "position": 100}], "angle": 90}
        plain, _ = editor.apply_edits(self.base, self.edits(backgroundFill=fill))
        clear, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill=fill, pattern={"kind": "dots", "opacity": 0, "size": 16}))
        self.assertEqual(plain, clear)

    def test_pattern_goes_over_the_firmware_picture(self):
        base = bytearray(self.base)
        base[editor.IMAGE_OFFSET:editor.IMAGE_END] = struct.pack(">H", 0x001F) * (320 * 240)
        payload, _ = editor.apply_edits(bytes(base), self.edits(
            pattern={"kind": "grid", "opacity": 100, "size": 8}))
        self.assertEqual(self.pixel(payload, 8, 3), 0xFFFF)
        self.assertEqual(self.pixel(payload, 3, 3), 0x001F)

    def test_pattern_takes_a_color(self):
        payload, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill={"kind": "solid", "color": "#000000"},
            pattern={"kind": "grid", "opacity": 100, "size": 16, "color": "#ff0000"},
        ))
        self.assertEqual(self.pixel(payload, 0, 5), 0xF800)

    def picture(self, width, height, color):
        from PIL import Image

        out = io.BytesIO()
        Image.new("RGBA", (width, height), color).save(out, format="PNG")
        return __import__("base64").b64encode(out.getvalue()).decode()

    def test_overlay_picture_is_placed_once_around_its_center(self):
        payload, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill={"kind": "solid", "color": "#000000"},
            overlay={"image": self.picture(10, 10, "#ffffff"), "opacity": 100, "width": 20, "height": 20, "x": 50, "y": 50, "repeat": False},
        ))
        self.assertEqual(self.pixel(payload, 160, 120), 0xFFFF)
        self.assertEqual(self.pixel(payload, 150, 110), 0xFFFF)  # 20 px square from (150, 110)
        self.assertEqual(self.pixel(payload, 149, 120), 0)
        self.assertEqual(self.pixel(payload, 170, 120), 0)
        self.assertEqual(self.pixel(payload, 10, 10), 0)

    def test_repeated_overlay_fills_the_screen_and_sits_over_the_pattern(self):
        half = self.picture(10, 10, (255, 0, 0, 255))
        payload, _ = editor.apply_edits(self.base, self.edits(
            backgroundFill={"kind": "solid", "color": "#000000"},
            pattern={"kind": "grid", "opacity": 100, "size": 8},
            overlay={"image": half, "opacity": 100, "width": 10, "height": 10, "x": 0, "y": 0, "repeat": True},
        ))
        self.assertEqual(self.pixel(payload, 0, 0), 0xF800)
        self.assertEqual(self.pixel(payload, 317, 238), 0xF800)

    def test_photo_is_placed_like_an_overlay_on_black(self):
        wide = self.picture(40, 20, "#ffffff")
        photo = {"opacity": 100, "width": 320, "height": 160, "x": 50, "y": 50, "repeat": False}  # fit
        payload, _ = editor.apply_edits(self.base, self.edits(image=wide, photo=photo))
        self.assertEqual(self.pixel(payload, 0, 40), 0xFFFF)
        self.assertEqual(self.pixel(payload, 319, 199), 0xFFFF)
        self.assertEqual(self.pixel(payload, 160, 39), 0)  # black bars above and below
        self.assertEqual(self.pixel(payload, 160, 200), 0)
        half, _ = editor.apply_edits(self.base, self.edits(image=wide, photo={**photo, "opacity": 50}))
        self.assertTrue(all(120 <= c <= 136 for c in editor.rgb888(self.pixel(half, 160, 120))))
        with self.assertRaises(ValueError):
            editor.apply_edits(self.base, self.edits(image=wide))

    def test_firmware_picture_can_be_placed_like_a_photo(self):
        stock = {"width": 320, "height": 240, "x": 50, "y": 50, "opacity": 100, "repeat": False}
        base = bytearray(self.base)
        base[editor.IMAGE_OFFSET:editor.IMAGE_END] = b"\xff" * (editor.IMAGE_END - editor.IMAGE_OFFSET)  # white
        untouched, _ = editor.apply_edits(base, self.edits(photo=stock))
        plain, _ = editor.apply_edits(base, self.edits())
        self.assertEqual(untouched, plain)
        shrunk, _ = editor.apply_edits(base, self.edits(photo={**stock, "width": 160, "height": 120}))
        self.assertEqual(self.pixel(shrunk, 10, 10), 0)  # black around the smaller picture
        self.assertEqual(self.pixel(shrunk, 160, 120), 0xFFFF)

    def test_every_pattern_draws_and_turns(self):
        for kind in editor.PATTERNS:
            for rotation in (0, 45):
                with self.subTest(kind=kind, rotation=rotation):
                    layer = editor.pattern_overlay({"kind": kind, "opacity": 100, "size": 16, "rotation": rotation})
                    self.assertEqual(layer.size, (320, 240))
                    self.assertGreater(sum(layer.getchannel("A").histogram()[128:]), 300)  # something is drawn

    def test_blend_formulas_match_css(self):
        blend = editor.blend
        self.assertAlmostEqual(blend("multiply", 128, 128), 128 * 128 / 255)
        self.assertAlmostEqual(blend("screen", 0, 200), 200)
        self.assertAlmostEqual(blend("difference", 200, 50), 150)
        self.assertAlmostEqual(blend("overlay", 51, 255), 102)  # dark backdrop: multiply by twice
        self.assertAlmostEqual(blend("soft-light", 255, 0), 255)
        self.assertAlmostEqual(blend("normal", 10, 99), 99)

    def test_blended_pattern_on_pictures_and_gradients(self):
        from PIL import Image
        pattern = {"kind": "checker", "opacity": 100, "size": 64, "color": "#4080ff", "blend": "multiply"}
        layers = editor.overlays({"pattern": pattern})
        on = (100, 10)  # a pixel the checker covers
        self.assertEqual(layers[0][0].getpixel(on)[3], 255)
        picture = editor.decode_pixels(editor.with_overlay(Image.new("RGB", editor.SIZE, (200, 200, 200)), layers))
        gradient = editor.decode_pixels(editor.gradient_pixels(
            {"kind": "linear", "angle": 180, "stops": [(0, (200, 200, 200)), (1, (200, 200, 200))]}, layers))
        want = [200 * c / 255 for c in (0x40, 0x80, 0xff)]
        for got in (picture.getpixel(on), gradient.getpixel(on)):
            for channel, expected in zip(got, want):
                self.assertLessEqual(abs(channel - expected), 8)  # RGB565 steps
        self.assertLessEqual(abs(picture.getpixel((10, 10))[0] - 200), 8)  # uncovered: the background
        with self.assertRaises(ValueError):
            editor.overlays({"pattern": {**pattern, "blend": "burn"}})

    def test_weight_thickens_lines(self):
        for kind in ("grid", "lines", "diagonal", "crosshatch", "plus", "waves", "dots", "rings", "spiral"):
            with self.subTest(kind=kind):
                def cover(weight):
                    alpha = editor.pattern_overlay({"kind": kind, "opacity": 100, "size": 16, "weight": weight}).getchannel("A")
                    return sum(alpha.getdata())
                self.assertEqual(cover(1), sum(editor.pattern_overlay({"kind": kind, "opacity": 100, "size": 16}).getchannel("A").getdata()))
                self.assertGreater(cover(3), cover(1) * 2)
        lines = editor.pattern_overlay({"kind": "lines", "opacity": 100, "size": 8, "weight": 3}).getchannel("A")
        self.assertEqual([lines.getpixel((0, y)) for y in range(8)], [255, 255, 255, 0, 0, 0, 0, 0])
        floor = editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16, "weight": 4, "tilt": 60})
        self.assertIsNotNone(floor)
        for bad in (0, 17, 2.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                editor.pattern_overlay({"kind": "grid", "opacity": 50, "size": 16, "weight": bad})

    def test_tilted_floor_recedes_to_a_horizon(self):
        flat = editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16})
        self.assertEqual(flat.tobytes(), editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16, "tilt": 0, "surface": "both"}).tobytes())
        floor = editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16, "tilt": 75}).getchannel("A")
        horizon = 120 - round(editor.FOCAL / math.tan(math.radians(75)))  # row 88
        sky = floor.crop((0, 0, 320, horizon - 1)).getextrema()
        ground = floor.crop((0, 200, 320, 240)).getextrema()
        self.assertEqual(sky, (0, 0))  # nothing above the horizon
        self.assertEqual(ground[1], 255)  # crisp lines up close
        mirrored = editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16, "tilt": 75, "surface": "both"}).getchannel("A")
        self.assertEqual(mirrored.getpixel((100, 2 * horizon - 230)), mirrored.getpixel((100, 229)))  # sky mirrors the floor
        self.assertGreater(mirrored.crop((0, 0, 320, 40)).getextrema()[1], 100)

    def test_looking_up_puts_the_horizon_low(self):
        # Looking up, the floor that shows is far away: a big checker keeps solid squares.
        alpha = editor.pattern_overlay({"kind": "checker", "opacity": 100, "size": 64, "tilt": 120, "fade": 0}).getchannel("A")
        horizon = 120 + round(editor.FOCAL / math.tan(math.radians(60)))  # row 189
        self.assertEqual(alpha.crop((0, 0, 320, horizon - 2)).getextrema(), (0, 0))
        self.assertGreater(alpha.crop((0, horizon + 20, 320, 240)).getextrema()[1], 200)

    def test_reflection_lets_the_camera_look_up_at_the_floor_overhead(self):
        # Past the plain floor's limit only the reflection shows: it fills the screen, fading near
        # the horizon below the screen instead of vanishing.
        alpha = editor.pattern_overlay({"kind": "checker", "opacity": 100, "size": 32, "tilt": 160, "fade": 35,
                                        "surface": "both"}).getchannel("A")
        self.assertEqual(alpha.crop((0, 0, 320, 40)).getextrema(), (0, 255))
        self.assertEqual(editor.pattern_overlay({"kind": "grid", "opacity": 100, "size": 16, "tilt": 133}).getchannel("A").crop((0, 200, 320, 240)).getextrema()[1] > 0, True)

    def test_a_ceiling_is_the_floor_upside_down(self):
        settings = {"kind": "diagonal", "opacity": 100, "size": 16, "tilt": 70, "rotation": 20}
        floor = editor.pattern_overlay(settings).getchannel("A")
        ceiling = editor.pattern_overlay({**settings, "surface": "ceiling"}).getchannel("A")
        self.assertEqual(ceiling.tobytes(), floor.transpose(editor_image().Transpose.FLIP_TOP_BOTTOM).tobytes())
        self.assertEqual(ceiling.crop((0, 200, 320, 240)).getextrema(), (0, 0))  # nothing below the horizon

    def test_thick_waves_keep_their_thickness(self):
        # Each column crosses the wave once per tile; a stroke `weight` thick across the line
        # covers weight * hypot(1, slope) of it, crests included (none cut flat at the tile edge).
        weight = 8
        width, height, tile = editor.pattern_alpha("waves", 16, weight)
        middle = (height - 1) / 2
        for x in range(width):
            slope = middle * 2 * math.pi / width * math.cos(2 * math.pi * (x + 0.5) / width)
            covered = sum(tile[y * width + x] for y in range(height)) / 255
            self.assertAlmostEqual(covered, weight * math.hypot(1, slope), delta=1.2, msg=x)

    def test_fade_dims_the_floor_toward_the_horizon(self):
        def near_horizon(fade):
            alpha = editor.pattern_overlay({"kind": "checker", "opacity": 100, "size": 8, "tilt": 70, "fade": fade}).getchannel("A")
            return sum(alpha.crop((0, 85, 320, 95)).getdata())
        self.assertLess(near_horizon(100), near_horizon(0) / 2)

    def test_bad_perspective_is_refused(self):
        for bad in ({"tilt": 134}, {"tilt": 180, "surface": "both"}, {"tilt": -1}, {"fade": 101}, {"surface": "wall"}, {"tilt": 140, "surface": "ceiling"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                editor.pattern_overlay({"kind": "grid", "opacity": 50, "size": 16, "tilt": 40, **bad})

    def test_size_is_the_spacing_down_to_two_pixels(self):
        for kind in ("lines", "diagonal", "grid"):
            with self.subTest(kind=kind):
                alpha = editor.pattern_overlay({"kind": kind, "opacity": 100, "size": 2}).getchannel("A")
                row = [alpha.getpixel((x, 1)) for x in range(8)] if kind != "lines" else [alpha.getpixel((0, y)) for y in range(8)]
                self.assertEqual((sorted(row[:2]), row), ([0, 255], row[:2] * 4))  # every other pixel

    def test_no_rotation_draws_as_before(self):
        plain = editor.pattern_overlay({"kind": "lines", "opacity": 100, "size": 16})
        self.assertEqual(plain.tobytes(), editor.pattern_overlay({"kind": "lines", "opacity": 100, "size": 16, "rotation": 0}).tobytes())

    def test_turning_lines_a_quarter_makes_them_upright(self):
        upright = editor.pattern_overlay({"kind": "lines", "opacity": 100, "size": 16, "rotation": 90}).getchannel("A")
        column = [upright.getpixel((x, 120)) for x in range(320)]
        self.assertEqual(len(set(upright.getpixel((40, y)) for y in range(20, 220))), 1)  # one column is all one value
        self.assertGreater(max(column), 200)
        self.assertLess(min(column), 50)

    def test_bad_patterns_are_refused(self):
        for pattern in ({"kind": "plaid", "opacity": 50, "size": 16},
                        {"kind": "grid", "opacity": 150, "size": 16},
                        {"kind": "grid", "opacity": 50, "size": 1},
                        {"kind": "grid", "opacity": 50, "size": 16, "color": "red"},
                        {"kind": "image", "opacity": 50, "size": 16},
                        {"kind": "grid", "opacity": 50, "size": 16, "rotation": 200},
                        {"kind": "grid", "opacity": 50, "size": 16, "rotation": "45"}):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                editor.apply_edits(self.base, self.edits(pattern=pattern))
        good = self.picture(4, 4, "#ffffff")
        for overlay in ({"opacity": 50, "width": 40, "height": 40, "x": 50, "y": 50},
                        {"image": good, "opacity": 50, "width": 2000, "height": 40, "x": 50, "y": 50},
                        {"image": good, "opacity": 50, "width": 40, "x": 50, "y": 50},
                        {"image": good, "opacity": 50, "width": 40, "height": 40, "x": 150, "y": 50},
                        {"image": good, "opacity": 50, "width": 40, "height": 40, "x": 50, "y": 50, "repeat": "yes"}):
            with self.subTest(overlay=overlay), self.assertRaises(ValueError):
                editor.apply_edits(self.base, self.edits(overlay=overlay))



    def stock(self, pixel_at):
        """A base package whose firmware picture is pixel_at(x, y) -> RGB565."""
        base = bytearray(self.base)
        base[editor.IMAGE_OFFSET:editor.IMAGE_END] = b"".join(
            struct.pack(">H", pixel_at(x, y)) for y in range(240) for x in range(320))
        return bytes(base)

    def test_darken_and_duotone_filter_the_firmware_picture(self):
        white = self.stock(lambda x, y: 0xFFFF)
        payload, _ = editor.apply_edits(white, self.edits(filters={"darken": 50}))
        self.assertTrue(all(120 <= c <= 136 for c in editor.rgb888(self.pixel(payload, 100, 100))))
        split = self.stock(lambda x, y: 0xFFFF if x >= 160 else 0)
        payload, _ = editor.apply_edits(split, self.edits(filters={"duotone": ["#200040", "#ffd080"]}))
        near = lambda pixel, hex: all(abs(a - b) <= 20 for a, b in zip(editor.rgb888(pixel), bytes.fromhex(hex[1:])))  # the firmware's white is 248, 252, 248
        self.assertTrue(near(self.pixel(payload, 10, 10), "#200040"))  # dithered to RGB565
        self.assertTrue(near(self.pixel(payload, 300, 10), "#ffd080"))

    def test_pixelate_makes_blocks_from_the_top_left(self):
        checker = self.stock(lambda x, y: 0xFFFF if (x + y) % 2 else 0)
        payload, _ = editor.apply_edits(checker, self.edits(filters={"pixelate": 8}))
        block = {self.pixel(payload, x, y) for x in range(8, 16) for y in range(8, 16)}
        self.assertEqual(len(block), 1)

    def test_blur_softens_an_edge(self):
        split = self.stock(lambda x, y: 0xFFFF if x >= 160 else 0)
        sharp, _ = editor.apply_edits(split, self.edits(filters={"blur": 0}))
        soft, _ = editor.apply_edits(split, self.edits(filters={"blur": 4}))
        self.assertEqual(self.pixel(sharp, 158, 50), 0)
        self.assertTrue(0 < self.pixel(soft, 158, 50) < 0xFFFF)

    def test_filters_are_checked(self):
        for filters in ({"sharpen": 1}, {"blur": 99}, {"pixelate": 2.5}, {"duotone": ["#000000"]}, {"darken": -1}):
            with self.subTest(filters=filters), self.assertRaises((ValueError, editor.argparse.ArgumentTypeError)):
                editor.apply_edits(self.base, self.edits(filters=filters))
        with self.assertRaises(ValueError):
            editor.apply_edits(self.base, self.edits(backgroundFill={"kind": "solid", "color": "#000000"}, filters={"blur": 2}))

    def test_grain_is_fixed_and_works_on_any_background(self):
        gray = {"kind": "solid", "color": "#808080"}
        plain, _ = editor.apply_edits(self.base, self.edits(backgroundFill=gray))
        none, _ = editor.apply_edits(self.base, self.edits(backgroundFill=gray, grain=0))
        self.assertEqual(plain, none)
        once, _ = editor.apply_edits(self.base, self.edits(backgroundFill=gray, grain=40))
        again, _ = editor.apply_edits(self.base, self.edits(backgroundFill=gray, grain=40))
        self.assertEqual(once, again)
        self.assertGreater(len({self.pixel(once, x, 7) for x in range(64)}), 4)
        fill = {"kind": "linear", "stops": [{"color": "#102030", "position": 0}, {"color": "#405060", "position": 100}], "angle": 90}
        smooth, _ = editor.apply_edits(self.base, self.edits(backgroundFill=fill))
        grainy, _ = editor.apply_edits(self.base, self.edits(backgroundFill=fill, grain=40))
        self.assertNotEqual(smooth, grainy)
        photo, _ = editor.apply_edits(self.stock(lambda x, y: 0x8410), self.edits(grain=40))
        self.assertGreater(len({self.pixel(photo, x, 7) for x in range(64)}), 4)
        with self.assertRaises(ValueError):
            editor.apply_edits(self.base, self.edits(backgroundFill=gray, grain=61))

    def test_pattern_gradient_runs_across_the_screen(self):
        def near(pixel, rgb):
            return all(abs(a - b) <= 12 for a, b in zip(editor.rgb888(pixel), rgb))
        black = {"kind": "solid", "color": "#000000"}
        lines = {"kind": "lines", "opacity": 100, "size": 4, "color": "#ff0080", "gradient": {"color": "#00ffff", "angle": 180}}
        payload, _ = editor.apply_edits(self.base, self.edits(backgroundFill=black, pattern=lines))
        self.assertTrue(near(self.pixel(payload, 100, 0), (255, 0, 128)))  # top: the pattern color
        self.assertTrue(near(self.pixel(payload, 100, 236), (0, 255, 255)))  # bottom: the gradient's
        self.assertEqual(self.pixel(payload, 100, 1), 0)  # between lines: untouched
        sideways = dict(lines, gradient={"color": "#00ffff", "angle": 90})
        payload, _ = editor.apply_edits(self.base, self.edits(backgroundFill=black, pattern=sideways))
        self.assertTrue(near(self.pixel(payload, 0, 0), (255, 0, 128)))
        self.assertTrue(near(self.pixel(payload, 319, 0), (0, 255, 255)))
        # Blended, on a gradient background and on the firmware picture, it still draws.
        for blend in ("screen", "soft-light"):
            with self.subTest(blend=blend):
                fill = {"kind": "linear", "stops": [{"color": "#203040", "position": 0}, {"color": "#405060", "position": 100}], "angle": 90}
                editor.apply_edits(self.base, self.edits(backgroundFill=fill, pattern=dict(lines, blend=blend)))
                editor.apply_edits(self.base, self.edits(backgroundFill=black, pattern=dict(lines, blend=blend)))
                editor.apply_edits(self.base, self.edits(pattern=dict(lines, blend=blend)))

    def test_pattern_gradient_is_checked(self):
        black = {"kind": "solid", "color": "#000000"}
        for gradient in ({"color": "red", "angle": 0}, {"color": "#ffffff", "angle": 400}, {"color": "#ffffff", "stops": 3}, "#ffffff"):
            with self.subTest(gradient=gradient), self.assertRaises(ValueError):
                editor.apply_edits(self.base, self.edits(backgroundFill=black, pattern={"kind": "grid", "opacity": 50, "size": 8, "gradient": gradient}))

    def test_grain_values_match_the_browser(self):
        # grainValue() in tc22_editor.html gives these too (checked by the browser test).
        self.assertEqual([editor.grain_value(x, y) for x, y in ((0, 0), (1, 0), (0, 1), (319, 239), (17, 42))],
                         GRAIN_SAMPLES)

class FakeDisk:
    """Stands in for Win32Disk, recording every call."""

    def __init__(self, locks=(True,), number=1, length=replay.IMAGE_SIZE, fail_write=None):
        self.calls, self.locks = [], list(locks)
        self.number, self.length, self.fail_write = number, length, fail_write

    def open_volume(self, path):
        self.calls.append(("open_volume", path))
        return "volume"

    def device_number(self, handle):
        self.calls.append(("number", handle))
        return self.number

    def lock(self, handle):
        self.calls.append(("lock",))
        return self.locks.pop(0) if self.locks else False

    def dismount(self, handle):
        self.calls.append(("dismount",))

    def unlock(self, handle):
        self.calls.append(("unlock",))

    def open_disk(self, number):
        self.calls.append(("open_disk", number))
        return "disk"

    def disk_length(self, handle):
        return self.length

    def read(self, handle, size):
        self.calls.append(("read", size))
        return b"image"

    def write_at(self, handle, offset, data):
        self.calls.append(("write", offset, len(data)))
        if offset == self.fail_write:
            raise OSError("The device is not ready")

    def close(self, handle):
        self.calls.append(("close", handle))


class WindowsRawTransferTests(unittest.TestCase):
    station = windows.Station("usb", "disk", 1, "E", "\\\\?\\Volume{b11a3962-df7b-11f1-a3da-f42679811671}\\")
    plan = [(2, b"a" * replay.SECTOR), (52, b"b" * replay.CHUNK_SIZE)]

    def run_flash(self, api, write=True):
        seen = []

        def build_plan(baseline):
            seen.append(baseline)
            return self.plan

        with contextlib.redirect_stdout(io.StringIO()) as output:
            windows.raw_flash(self.station, build_plan, write, api=api, sleep=lambda _: None)
        return seen, output.getvalue()

    def test_writes_the_plan_in_order_with_the_volume_locked_and_dismounted(self):
        api = FakeDisk()
        seen, output = self.run_flash(api)
        self.assertEqual(seen, [b"image"])
        self.assertEqual(api.calls, [
            ("open_volume", self.station.volume_path), ("number", "volume"), ("lock",), ("dismount",),
            ("open_disk", 1), ("number", "disk"), ("read", replay.IMAGE_SIZE),
            ("write", 2 * replay.SECTOR, replay.SECTOR), ("write", 52 * replay.SECTOR, replay.CHUNK_SIZE),
            ("close", "disk"), ("unlock",), ("close", "volume"),
        ])
        self.assertIn("Write 2/2: sector 52", output)
        self.assertIn("UPDATA SUCCESS", output)

    def test_read_only_run_writes_nothing(self):
        api = FakeDisk()
        self.run_flash(api, write=False)
        self.assertFalse([call for call in api.calls if call[0] == "write"])

    def test_a_volume_on_another_disk_is_refused_before_opening_any_disk(self):
        api = FakeDisk(number=2)
        with self.assertRaisesRegex(ValueError, "not on the validated disk"):
            self.run_flash(api)
        self.assertNotIn(("open_disk", 1), api.calls)
        self.assertEqual(api.calls[-1], ("close", "volume"))

    def test_an_open_drive_is_dismounted_and_then_locked(self):
        api = FakeDisk(locks=[False] * windows.LOCK_ATTEMPTS + [True])
        self.run_flash(api)
        first_dismount = api.calls.index(("dismount",))
        self.assertEqual(api.calls[first_dismount + 1], ("lock",))
        self.assertIn(("write", 2 * replay.SECTOR, replay.SECTOR), api.calls)

    def test_a_drive_that_never_locks_is_not_written(self):
        api = FakeDisk(locks=[])
        with self.assertRaisesRegex(ValueError, "would not release"):
            self.run_flash(api)
        self.assertNotIn(("open_disk", 1), api.calls)

    def test_a_disk_of_the_wrong_size_is_not_read(self):
        api = FakeDisk(length=4 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.run_flash(api)
        self.assertNotIn(("read", replay.IMAGE_SIZE), api.calls)

    def test_a_failed_write_stops_and_points_at_the_station_display(self):
        api = FakeDisk(fail_write=2 * replay.SECTOR)
        with self.assertRaisesRegex(ValueError, "write 1 failed: The device is not ready; check the station display"):
            self.run_flash(api)
        self.assertEqual(len([call for call in api.calls if call[0] == "write"]), 1)
        self.assertEqual(api.calls[-2:], [("unlock",), ("close", "volume")])

    @unittest.skipUnless(sys.platform == "win32", "Win32 calls")
    def test_win32_reads_and_writes_at_offsets(self):
        # The same CreateFileW/SetFilePointerEx/ReadFile/WriteFile path as the disk, on a plain file.
        api = windows.Win32Disk()
        self.assertIsInstance(windows.is_admin(), bool)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "disk.img"
            path.write_bytes(bytes(4 * replay.SECTOR))
            handle = api._open(str(path))
            try:
                api.write_at(handle, 2 * replay.SECTOR, b"\x5a" * replay.SECTOR)
                data = api.read(handle, 4 * replay.SECTOR)
            finally:
                api.close(handle)
        self.assertEqual(data, bytes(2 * replay.SECTOR) + b"\x5a" * replay.SECTOR + bytes(replay.SECTOR))

    def test_the_elevated_copy_output_is_relayed_line_by_line(self):
        source = io.StringIO("Write 1/13: sector 28\r\nWrite 2/")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            pending = windows._relay(source, "")
        self.assertEqual(output.getvalue(), "Write 1/13: sector 28\n")
        self.assertEqual(pending, "Write 2/")

    def test_the_elevated_copy_gets_the_same_request_with_an_absolute_package(self):
        args = flash.argparse.Namespace(read_media=False, write=True, allow_downgrade=False,
                                        installed_version=None, package=Path("theme.gbn"))
        self.assertEqual(flash.elevated_arguments(args), ["--write", str(Path("theme.gbn").resolve())])


if __name__ == "__main__":
    unittest.main()
