import re
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from dim2zip.cli import convert, convert_onezip, main
from dim2zip.image import FatImage, ImageError

DOS_DATE = ((2020 - 1980) << 9) | (1 << 5) | 2  # 2020-01-02
DOS_TIME = (3 << 11) | (4 << 5) | 3  # 03:04:06


def dir_entry(name, ext=b"", attr=0x20, cluster=0, size=0, extra=b""):
    entry = bytearray(32)
    entry[0:8] = name.ljust(8, b" ")[:8]
    entry[8:11] = ext.ljust(3, b" ")[:3]
    entry[11] = attr
    entry[12:22] = extra.ljust(10, b" ")[:10]
    struct.pack_into("<H", entry, 22, DOS_TIME)
    struct.pack_into("<H", entry, 24, DOS_DATE)
    struct.pack_into("<H", entry, 26, cluster)
    struct.pack_into("<I", entry, 28, size)
    return bytes(entry)


class ImageBuilder:
    """Build a synthetic FAT12/FAT16 image."""

    def __init__(
        self,
        bytes_per_sector=1024,
        sectors_per_cluster=1,
        reserved=1,
        fat_count=2,
        root_entries=192,
        total_sectors=1232,
        fat_size=2,
    ):
        self.bps = bytes_per_sector
        self.spc = sectors_per_cluster
        self.reserved = reserved
        self.fat_count = fat_count
        self.root_entries = root_entries
        self.total_sectors = total_sectors
        self.fat_size = fat_size
        self.cluster_size = self.bps * self.spc
        root_sectors = (root_entries * 32 + self.bps - 1) // self.bps
        self.data_offset = (
            reserved + fat_count * fat_size + root_sectors
        ) * self.bps
        data_sectors = total_sectors - (
            reserved + fat_count * fat_size + root_sectors
        )
        self.fat_bits = 12 if data_sectors // self.spc < 4085 else 16
        self.fat = bytearray(fat_size * self.bps)
        if self.fat_bits == 12:
            self.fat[0:3] = b"\xfe\xff\xff"
        else:
            self.fat[0:4] = b"\xf8\xff\xff\xff"
        self.clusters = {}
        self.next_cluster = 2
        self.root = []

    def set_fat(self, cluster, value):
        if self.fat_bits == 12:
            offset = cluster * 3 // 2
            current = struct.unpack_from("<H", self.fat, offset)[0]
            if cluster & 1:
                current = (current & 0x000F) | (value << 4)
            else:
                current = (current & 0xF000) | value
            struct.pack_into("<H", self.fat, offset, current)
        else:
            struct.pack_into("<H", self.fat, cluster * 2, value)

    def alloc(self, data):
        """Store data in a fresh cluster chain; return the first cluster."""
        if not data:
            return 0
        count = (len(data) + self.cluster_size - 1) // self.cluster_size
        first = self.next_cluster
        for i in range(count):
            cluster = self.next_cluster
            self.next_cluster += 1
            chunk = data[i * self.cluster_size : (i + 1) * self.cluster_size]
            self.clusters[cluster] = chunk.ljust(self.cluster_size, b"\x00")
            end = 0xFFF if self.fat_bits == 12 else 0xFFFF
            self.set_fat(cluster, end if i == count - 1 else cluster + 1)
        return first

    def build(self):
        image = bytearray(self.total_sectors * self.bps)
        struct.pack_into("<H", image, 11, self.bps)
        image[13] = self.spc
        struct.pack_into("<H", image, 14, self.reserved)
        image[16] = self.fat_count
        struct.pack_into("<H", image, 17, self.root_entries)
        struct.pack_into("<H", image, 19, self.total_sectors)
        image[21] = 0xFE
        struct.pack_into("<H", image, 22, self.fat_size)
        fat_offset = self.reserved * self.bps
        image[fat_offset : fat_offset + len(self.fat)] = self.fat
        root_offset = (self.reserved + self.fat_count * self.fat_size) * self.bps
        root_data = b"".join(self.root)
        image[root_offset : root_offset + len(root_data)] = root_data
        for cluster, data in self.clusters.items():
            offset = self.data_offset + (cluster - 2) * self.cluster_size
            image[offset : offset + len(data)] = data
        return bytes(image)


def standard_image():
    """A standard X68000 2HD image with assorted entries."""
    b = ImageBuilder()
    hello = b"Hello, Human68k!\n"
    big = bytes(range(256)) * 6  # 1536 bytes, spans two clusters
    inner = b"inside a directory"
    sjis_name = "日本語".encode("cp932")  # 6 bytes, fits the 8-byte field

    inner_cluster = b.alloc(inner)
    empty_cluster = b.alloc(b"\x00" * 32)
    sub_entries = [
        dir_entry(b".", attr=0x10),
        dir_entry(b"..", attr=0x10),
        dir_entry(b"INNER", b"TXT", cluster=inner_cluster, size=len(inner)),
        dir_entry(b"EMPTY", attr=0x10, cluster=empty_cluster),
    ]
    sub_cluster = b.alloc(b"".join(sub_entries))

    hello_cluster = b.alloc(hello)
    big_cluster = b.alloc(big)
    sjis_cluster = b.alloc(b"sjis")
    long_cluster = b.alloc(b"long name")

    deleted = bytearray(dir_entry(b"DELETED", b"TXT", cluster=hello_cluster, size=5))
    deleted[0] = 0xE5
    b.root = [
        dir_entry(b"X68KDISK", attr=0x08),  # volume label
        dir_entry(b"HELLO", b"TXT", cluster=hello_cluster, size=len(hello)),
        dir_entry(b"BIG", b"BIN", cluster=big_cluster, size=len(big)),
        dir_entry(sjis_name, b"TXT", cluster=sjis_cluster, size=4),
        # TwentyOne 18.3 name: LONGFILENAME12345.X
        dir_entry(
            b"LONGFILE",
            b"X",
            cluster=long_cluster,
            size=9,
            extra=b"NAME12345",
        ),
        bytes(deleted),
        dir_entry(b"DIR1", attr=0x10, cluster=sub_cluster),
    ]
    return b.build()


def dim_wrap(payload, media=0):
    header = bytearray(256)
    header[0] = media
    for i in range(154):
        header[1 + i] = 1
    header[0xAB : 0xAB + 11] = b"DIFC HEADER"
    return bytes(header) + payload


class Dim2ZipTest(unittest.TestCase):
    def convert_to_zip(self, data, name="disk.dim"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / name
        src.write_bytes(data)
        out = Path(tmp.name) / "out.zip"
        count = convert(src, out)
        return count, zipfile.ZipFile(out)

    def test_dim_conversion(self):
        count, archive = self.convert_to_zip(dim_wrap(standard_image()))
        names = archive.namelist()
        self.assertEqual(count, 5)
        self.assertIn("HELLO.TXT", names)
        self.assertIn("BIG.BIN", names)
        self.assertIn("日本語.TXT", names)
        self.assertIn("LONGFILENAME12345.X", names)
        self.assertIn("DIR1/INNER.TXT", names)
        self.assertIn("DIR1/EMPTY/", names)
        self.assertNotIn("DELETED.TXT", names)
        self.assertFalse(any("_" in name for name in names))
        self.assertNotIn("X68KDISK", names)
        self.assertEqual(archive.read("HELLO.TXT"), b"Hello, Human68k!\n")
        self.assertEqual(archive.read("BIG.BIN"), bytes(range(256)) * 6)
        self.assertEqual(archive.read("DIR1/INNER.TXT"), b"inside a directory")
        info = archive.getinfo("HELLO.TXT")
        self.assertEqual(info.date_time, (2020, 1, 2, 3, 4, 6))

    def test_xdf_conversion(self):
        count, archive = self.convert_to_zip(standard_image(), name="disk.xdf")
        self.assertEqual(count, 5)
        self.assertIn("HELLO.TXT", archive.namelist())

    def test_dim_with_missing_track(self):
        payload = standard_image()
        track_size = 8 * 1024
        # Drop the last (empty) track and clear its presence flag.
        dim = bytearray(dim_wrap(payload[:-track_size]))
        dim[1 + 153] = 0
        count, archive = self.convert_to_zip(bytes(dim))
        self.assertEqual(count, 5)
        self.assertEqual(archive.read("HELLO.TXT"), b"Hello, Human68k!\n")

    def test_fat16_image(self):
        b = ImageBuilder(
            bytes_per_sector=512,
            root_entries=16,
            total_sectors=5000,
            fat_size=20,
        )
        data = b"fat16 data" * 100
        cluster = b.alloc(data)
        b.root = [dir_entry(b"FILE", b"DAT", cluster=cluster, size=len(data))]
        count, archive = self.convert_to_zip(b.build(), name="disk.img")
        self.assertEqual(count, 1)
        self.assertEqual(archive.read("FILE.DAT"), data)

    def test_no_overwrite_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "disk.dim"
            src.write_bytes(dim_wrap(standard_image()))
            out = Path(tmp) / "out.zip"
            convert(src, out)
            with self.assertRaises(FileExistsError):
                convert(src, out)
            convert(src, out, force=True)

    def test_rex_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "disk.dim"
            src.write_bytes(dim_wrap(standard_image()))
            out = Path(tmp) / "out.zip"
            count = convert(src, out, rex=re.compile(r"\.txt$", re.IGNORECASE))
            names = zipfile.ZipFile(out).namelist()
            self.assertEqual(count, 3)
            self.assertEqual(
                sorted(names),
                ["DIR1/INNER.TXT", "HELLO.TXT", "日本語.TXT"],
            )

    def test_onezip(self):
        with tempfile.TemporaryDirectory() as tmp:
            srcs = []
            for stem in ("disk1", "disk2"):
                src = Path(tmp) / f"{stem}.dim"
                src.write_bytes(dim_wrap(standard_image()))
                srcs.append(src)
            out = Path(tmp) / "all.zip"
            count = convert_onezip(srcs, out)
            names = zipfile.ZipFile(out).namelist()
            self.assertEqual(count, 10)
            self.assertIn("disk1/HELLO.TXT", names)
            self.assertIn("disk2/DIR1/INNER.TXT", names)

    def test_error_names_the_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "broken.dim"
            src.write_bytes(b"\x00" * 4096)
            with self.assertRaises(ImageError) as ctx:
                convert(src, Path(tmp) / "out.zip")
            self.assertIn("broken.dim", str(ctx.exception))

    def test_onezip_skip_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.dim"
            good.write_bytes(dim_wrap(standard_image()))
            bad = Path(tmp) / "bad.dim"
            bad.write_bytes(b"\x00" * 4096)
            out = Path(tmp) / "all.zip"
            with self.assertRaises(ImageError):
                convert_onezip([good, bad], out)
            count = convert_onezip([good, bad], out, skip_errors=True)
            self.assertEqual(count, 5)
            self.assertIn("good/HELLO.TXT", zipfile.ZipFile(out).namelist())
            with self.assertRaises(ImageError):
                convert_onezip(
                    [bad], Path(tmp) / "none.zip", skip_errors=True
                )

    def test_main_list_and_skip_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.dim"
            good.write_bytes(dim_wrap(standard_image()))
            bad = Path(tmp) / "bad.dim"
            bad.write_bytes(b"\x00" * 4096)
            self.assertEqual(main(["--list", str(good)]), 0)
            self.assertEqual(main(["--test", str(good)]), 0)
            self.assertEqual(main(["--list", str(bad), str(good)]), 1)
            self.assertEqual(
                main(["--list", "--skip-errors", str(bad), str(good)]), 0
            )
            self.assertEqual(
                main(["--list", "--skip-errors", str(bad)]), 1
            )

    def test_human68k_big_endian_bpb(self):
        # 1440-sector (9 sectors/track) image with a Human68k BPB:
        # big-endian words at offset 18, FAT area of 3 sectors.
        b = ImageBuilder(fat_count=1, total_sectors=1440, fat_size=3)
        data = b"2hs data"
        cluster = b.alloc(data)
        b.root = [dir_entry(b"FILE", b"TXT", cluster=cluster, size=len(data))]
        image = bytearray(b.build())
        image[0] = 0x60
        image[2:18] = b"\x1e\x39SCFMT IPL v1.02"[:16]
        struct.pack_into(">H", image, 18, 1024)
        image[20] = 1
        image[21] = 3  # FAT size in sectors
        struct.pack_into(">H", image, 22, 1)
        struct.pack_into(">H", image, 24, 192)
        struct.pack_into(">H", image, 26, 1440)
        image[28] = 0xFB
        image[29] = 1  # FAT count
        count, archive = self.convert_to_zip(dim_wrap(bytes(image)))
        self.assertEqual(count, 1)
        self.assertEqual(archive.read("FILE.TXT"), data)

    def test_cyclic_directory(self):
        b = ImageBuilder()
        inner = b"goal"
        inner_cluster = b.alloc(inner)
        # The subdirectory entry points at its own cluster; the
        # cluster number is known before allocating the directory
        # because alloc() hands out clusters in order.
        sub_cluster = b.next_cluster
        sub_entries = [
            dir_entry(b".", attr=0x10, cluster=sub_cluster),
            dir_entry(b"..", attr=0x10),
            dir_entry(b"LOOP", attr=0x10, cluster=sub_cluster),
            dir_entry(b"GOAL", b"TXT", cluster=inner_cluster, size=len(inner)),
        ]
        assert b.alloc(b"".join(sub_entries)) == sub_cluster
        b.root = [dir_entry(b"MAZE", attr=0x10, cluster=sub_cluster)]
        count, archive = self.convert_to_zip(dim_wrap(b.build()))
        self.assertEqual(count, 1)
        self.assertIn("MAZE/LOOP/", archive.namelist())
        self.assertEqual(archive.read("MAZE/GOAL.TXT"), inner)

    def test_shifted_directory_entries(self):
        b = ImageBuilder()
        inner = b"hidden"
        inner_cluster = b.alloc(inner)
        sub_cluster = b.next_cluster
        sub_entries = [
            dir_entry(b".", attr=0x10, cluster=sub_cluster),
            dir_entry(b"..", attr=0x10),
            dir_entry(b"SECRET", b"TXT", cluster=inner_cluster, size=len(inner)),
        ]
        # Entries shifted two bytes into the cluster, behind junk.
        assert b.alloc(b"\r\n" + b"".join(sub_entries)) == sub_cluster
        b.root = [dir_entry(b"ONION", attr=0x10, cluster=sub_cluster)]
        count, archive = self.convert_to_zip(dim_wrap(b.build()))
        self.assertEqual(count, 1)
        self.assertEqual(archive.read("ONION/SECRET.TXT"), inner)

    def test_junk_entries_skipped(self):
        b = ImageBuilder()
        data = b"good"
        cluster = b.alloc(data)
        junk = bytearray(dir_entry(b"BAD", b"TXT", cluster=0, size=1 << 24))
        b.root = [
            bytes(junk),
            dir_entry(b"GOOD", b"TXT", cluster=cluster, size=len(data)),
        ]
        count, archive = self.convert_to_zip(dim_wrap(b.build()))
        self.assertEqual(count, 1)
        self.assertEqual(archive.namelist(), ["GOOD.TXT"])

    def test_check_mode(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "good.dim").write_bytes(dim_wrap(standard_image()))
            sub = root / "sub"
            sub.mkdir()
            (sub / "good.xdf").write_bytes(standard_image())
            (sub / "bad.dim").write_bytes(b"\x00" * 4096)
            (sub / "ignore.txt").write_bytes(b"not an image")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = main(["--check", tmp])
            self.assertEqual(result, 1)
            text = out.getvalue()
            self.assertIn("OK", text)
            self.assertIn("bad.dim", text)
            self.assertIn("checked 3 image(s): 2 ok, 1 failed", text)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = main(["--check", "-q", tmp])
            self.assertEqual(result, 1)
            self.assertNotIn("OK", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = main(["--check", str(root / "good.dim")])
            self.assertEqual(result, 0)
            self.assertIn("checked 1 image(s): 1 ok, 0 failed", out.getvalue())

    def test_2hde_bpb(self):
        # DOS-style BPB shifted one byte later, "2HDE" OEM field.
        b = ImageBuilder(fat_count=2, total_sectors=1440, fat_size=3)
        data = b"2hde data"
        cluster = b.alloc(data)
        b.root = [dir_entry(b"FILE", b"TXT", cluster=cluster, size=len(data))]
        image = bytearray(b.build())
        image[0:12] = b"` 2HDE v1.1\0"
        struct.pack_into("<H", image, 12, 1024)
        image[14] = 1
        struct.pack_into("<H", image, 15, 1)
        image[17] = 2
        struct.pack_into("<H", image, 18, 192)
        struct.pack_into("<H", image, 20, 1440)
        image[22] = 0x03
        struct.pack_into("<H", image, 23, 3)
        count, archive = self.convert_to_zip(dim_wrap(bytes(image)))
        self.assertEqual(count, 1)
        self.assertEqual(archive.read("FILE.TXT"), data)

    def test_blank_name_entries_skipped(self):
        b = ImageBuilder()
        data = b"real"
        cluster = b.alloc(data)
        blank = dir_entry(b"", attr=0x22, cluster=cluster, size=32768)
        b.root = [
            blank,
            dir_entry(b"REAL", b"TXT", cluster=cluster, size=len(data)),
        ]
        count, archive = self.convert_to_zip(dim_wrap(b.build()))
        self.assertEqual(count, 1)
        self.assertEqual(archive.namelist(), ["REAL.TXT"])

    def _set_fat12(self, image: bytearray, cluster: int, value: int) -> None:
        offset = 1024 + cluster * 3 // 2
        current = struct.unpack_from("<H", image, offset)[0]
        if cluster & 1:
            current = (current & 0x000F) | (value << 4)
        else:
            current = (current & 0xF000) | value
        struct.pack_into("<H", image, offset, current)

    def test_chain_not_followed_beyond_size(self):
        b = ImageBuilder()
        data = b"x" * 100
        cluster = b.alloc(data)
        b.root = [dir_entry(b"FILE", b"TXT", cluster=cluster, size=len(data))]
        image = bytearray(b.build())
        self._set_fat12(image, cluster, 0)  # free, but data is there
        count, archive = self.convert_to_zip(dim_wrap(bytes(image)))
        self.assertEqual(archive.read("FILE.TXT"), data)

    def test_short_chain_contiguous_rescue(self):
        b = ImageBuilder()
        data = bytes(range(256)) * 12  # 3072 bytes, 3 clusters
        cluster = b.alloc(data)
        b.root = [dir_entry(b"FILE", b"TXT", cluster=cluster, size=len(data))]
        image = bytearray(b.build())
        # Chain ends after the first cluster; the rest is free.
        self._set_fat12(image, cluster, 0xFFF)
        self._set_fat12(image, cluster + 1, 0)
        self._set_fat12(image, cluster + 2, 0)
        count, archive = self.convert_to_zip(dim_wrap(bytes(image)))
        self.assertEqual(archive.read("FILE.TXT"), data)
        # But not into clusters allocated to something else.
        self._set_fat12(image, cluster + 1, 0xFFF)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.dim"
            src.write_bytes(dim_wrap(bytes(image)))
            with self.assertRaises(ImageError):
                convert(src, Path(tmp) / "out.zip")

    def test_invalid_image(self):
        with self.assertRaises(ImageError):
            FatImage(b"\x00" * 4096)


if __name__ == "__main__":
    unittest.main()
