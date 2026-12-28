"""Read Human68k (Sharp X68000) FAT12/FAT16 disk images.

Supports DIM images (256-byte DIFC header) and headerless XDF/raw images.
The FAT filesystem is parsed directly; no external library is needed.

Human68k notes:
- The standard 2HD format is 77 cylinders x 2 heads x 8 sectors of
  1024 bytes (1232 KiB), FAT12, one sector per cluster.
- File names are Shift_JIS and case-sensitive.  With TwentyOne.x they
  may be up to 18 characters plus a 3-character extension: the extra
  10 characters live in the directory entry's reserved bytes
  (offset 12..21), which MS-DOS left unused.
- Only the first FAT is recorded; the second FAT area is reserved
  but not maintained.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterator

DIM_HEADER_SIZE = 256
DIM_SIGNATURE = b"DIFC HEADER"
DIM_SIGNATURE_OFFSET = 0xAB

# Standard X68000 2HD geometry, as used by the original C version's
# fake boot sector.
_STD_SECTOR_SIZE = 1024
_STD_SECTORS_PER_TRACK = 8
_STD_HEADS = 2
_STD_CYLINDERS = 77
_STD_TOTAL_SECTORS = _STD_CYLINDERS * _STD_HEADS * _STD_SECTORS_PER_TRACK
_STD_IMAGE_SIZE = _STD_TOTAL_SECTORS * _STD_SECTOR_SIZE
_STD_TRACK_SIZE = _STD_SECTORS_PER_TRACK * _STD_SECTOR_SIZE
_STD_TRACKS = _STD_CYLINDERS * _STD_HEADS

_ATTR_VOLUME_ID = 0x08
_ATTR_DIRECTORY = 0x10
_ATTR_LONG_NAME = 0x0F
_ATTR_READ_ONLY = 0x01


class ImageError(Exception):
    """The disk image cannot be read as a FAT12/FAT16 filesystem."""


@dataclass(frozen=True)
class Entry:
    """One file or directory found in the image."""

    path: str  # POSIX-style path inside the image, no leading slash
    is_dir: bool
    size: int
    date_time: tuple[int, int, int, int, int, int]  # for zipfile
    read_only: bool = False
    _start_cluster: int = field(default=0, repr=False)


@dataclass(frozen=True)
class _Bpb:
    bytes_per_sector: int
    sectors_per_cluster: int
    reserved_sectors: int
    fat_count: int
    root_entry_count: int
    total_sectors: int
    fat_size_sectors: int

    @property
    def root_dir_sectors(self) -> int:
        return (self.root_entry_count * 32 + self.bytes_per_sector - 1) // (
            self.bytes_per_sector
        )

    @property
    def fat_offset(self) -> int:
        return self.reserved_sectors * self.bytes_per_sector

    @property
    def root_dir_offset(self) -> int:
        return (
            self.reserved_sectors + self.fat_count * self.fat_size_sectors
        ) * self.bytes_per_sector

    @property
    def data_offset(self) -> int:
        return self.root_dir_offset + self.root_dir_sectors * self.bytes_per_sector

    @property
    def cluster_size(self) -> int:
        return self.sectors_per_cluster * self.bytes_per_sector

    @property
    def cluster_count(self) -> int:
        data_sectors = self.total_sectors - (
            self.reserved_sectors
            + self.fat_count * self.fat_size_sectors
            + self.root_dir_sectors
        )
        return data_sectors // self.sectors_per_cluster

    @property
    def fat_bits(self) -> int:
        return 12 if self.cluster_count < 4085 else 16


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def extract_payload(data: bytes) -> bytes:
    """Strip the DIM header, if present, returning the raw disk image.

    DIM track-presence flags (header bytes 1..160) mark tracks that
    are omitted from the file; for the standard X68000 2HD format
    those tracks are reconstructed as zeros so that sector offsets
    stay correct.
    """
    if len(data) < DIM_HEADER_SIZE:
        return data
    if data[DIM_SIGNATURE_OFFSET : DIM_SIGNATURE_OFFSET + len(DIM_SIGNATURE)] != (
        DIM_SIGNATURE
    ):
        return data

    media = data[0]
    payload = data[DIM_HEADER_SIZE:]
    if media == 0x00 and len(payload) < _STD_IMAGE_SIZE:
        flags = data[1 : 1 + _STD_TRACKS]
        out = bytearray()
        pos = 0
        for flag in flags:
            if flag:
                track = payload[pos : pos + _STD_TRACK_SIZE]
                if len(track) < _STD_TRACK_SIZE:
                    raise ImageError("DIM image is truncated")
                out += track
                pos += _STD_TRACK_SIZE
            else:
                out += bytes(_STD_TRACK_SIZE)
        if pos != len(payload):
            raise ImageError("DIM image size does not match its track flags")
        return bytes(out)
    return payload


def _validate_bpb(bpb: _Bpb) -> _Bpb:
    valid = (
        bpb.bytes_per_sector in (128, 256, 512, 1024, 2048, 4096)
        and bpb.sectors_per_cluster > 0
        and (bpb.sectors_per_cluster & (bpb.sectors_per_cluster - 1)) == 0
        and bpb.reserved_sectors >= 1
        and bpb.fat_count >= 1
        and bpb.root_entry_count > 0
        and bpb.total_sectors > 0
        and bpb.fat_size_sectors > 0
        and bpb.cluster_count > 0
        and bpb.cluster_count < 65525
    )
    if not valid:
        raise ImageError("no valid FAT12/FAT16 BPB in the boot sector")
    return bpb


def _parse_bpb(payload: bytes, base: int = 11) -> _Bpb:
    """Parse a DOS-style little-endian BPB starting at `base`."""
    if len(payload) < 512:
        raise ImageError("image is too small to contain a boot sector")
    return _validate_bpb(
        _Bpb(
            bytes_per_sector=_u16(payload, base),
            sectors_per_cluster=payload[base + 2],
            reserved_sectors=_u16(payload, base + 3),
            fat_count=payload[base + 5],
            root_entry_count=_u16(payload, base + 6),
            total_sectors=_u16(payload, base + 8)
            or (_u32(payload, 32) if base == 11 else 0),
            fat_size_sectors=_u16(payload, base + 11),
        )
    )


def _parse_2hde_bpb(payload: bytes) -> _Bpb:
    """Parse the 2HDE BPB: DOS-style, but shifted one byte later.

    The 2HDE format (1440 sectors of 1024 bytes, used by some
    1.44 MB X68000 disks) identifies itself with "2HDE" in the OEM
    field and puts the BPB at offset 12 instead of 11.
    """
    if len(payload) < 512 or payload[2:6] != b"2HDE":
        raise ImageError("no valid FAT12/FAT16 BPB in the boot sector")
    return _parse_bpb(payload, base=12)


def _parse_human68k_bpb(payload: bytes) -> _Bpb:
    """Parse the Human68k BPB: big-endian words starting at offset 18.

    Layout (after a 0x60 BRA.S and a 14-byte OEM string):
    bytes/sector (BE word), sectors/cluster, FAT size in sectors,
    reserved sectors (BE word), root entries (BE word), total
    sectors (BE word), media byte, FAT count.  Some formatters swap
    the FAT size and count bytes; only their product (the FAT area)
    matters here, because Human68k records a single FAT and the
    rest of the area is its continuation or reserved space.
    """
    if len(payload) < 512 or payload[0] != 0x60:
        raise ImageError("no valid FAT12/FAT16 BPB in the boot sector")
    be = lambda offset: struct.unpack_from(">H", payload, offset)[0]
    fat_area = payload[21] * payload[29]
    if payload[28] < 0xF0 or fat_area == 0:
        raise ImageError("no valid FAT12/FAT16 BPB in the boot sector")
    return _validate_bpb(
        _Bpb(
            bytes_per_sector=be(18),
            sectors_per_cluster=payload[20],
            reserved_sectors=be(22),
            fat_count=1,
            root_entry_count=be(24),
            total_sectors=be(26),
            fat_size_sectors=fat_area,
        )
    )


def _standard_bpb() -> _Bpb:
    return _Bpb(
        bytes_per_sector=_STD_SECTOR_SIZE,
        sectors_per_cluster=1,
        reserved_sectors=1,
        fat_count=2,
        root_entry_count=192,
        total_sectors=_STD_TOTAL_SECTORS,
        fat_size_sectors=2,
    )


class FatImage:
    """A parsed FAT12/FAT16 disk image (DIM or XDF/raw)."""

    def __init__(self, data: bytes) -> None:
        self._payload = extract_payload(data)
        self._bpb = self._detect_bpb()
        if self._bpb.data_offset > len(self._payload):
            raise ImageError("image is truncated before the data area")
        fat_end = self._bpb.fat_offset + self._bpb.fat_size_sectors * (
            self._bpb.bytes_per_sector
        )
        self._fat = self._payload[self._bpb.fat_offset : fat_end]
        if len(self._fat) < self._bpb.fat_size_sectors * self._bpb.bytes_per_sector:
            raise ImageError("image is truncated inside the FAT")

    def _detect_bpb(self) -> _Bpb:
        for parse in (_parse_bpb, _parse_2hde_bpb, _parse_human68k_bpb):
            try:
                return parse(self._payload)
            except ImageError:
                continue
        # Some Human68k boot sectors carry no usable BPB; the C
        # version always substituted the standard parameters.
        # Accept them only if the FAT and root directory look
        # plausible at the standard locations.
        bpb = _standard_bpb()
        if self._looks_like_standard(bpb):
            return bpb
        raise ImageError("no valid FAT12/FAT16 BPB in the boot sector")

    def _looks_like_standard(self, bpb: _Bpb) -> bool:
        if len(self._payload) < bpb.data_offset:
            return False
        # The FAT starts with the media byte (0xFE for X68000 2HD)
        # followed by 0xFF bytes for the reserved entries.
        fat_head = self._payload[bpb.fat_offset : bpb.fat_offset + 3]
        if fat_head not in (b"\xfe\xff\xff", b"\xff\xff\xff", b"\xf0\xff\xff"):
            return False
        first = self._payload[bpb.root_dir_offset]
        return first == 0x00 or first >= 0x20

    # -- cluster handling -------------------------------------------------

    def _next_cluster(self, cluster: int) -> int:
        if self._bpb.fat_bits == 12:
            offset = cluster * 3 // 2
            if offset + 2 > len(self._fat):
                raise ImageError(f"cluster {cluster} is outside the FAT")
            value = _u16(self._fat, offset)
            return (value >> 4) if cluster & 1 else (value & 0x0FFF)
        offset = cluster * 2
        if offset + 2 > len(self._fat):
            raise ImageError(f"cluster {cluster} is outside the FAT")
        return _u16(self._fat, offset)

    def _cluster_chain(self, start: int) -> Iterator[int]:
        end_of_chain = 0xFF8 if self._bpb.fat_bits == 12 else 0xFFF8
        bad = 0xFF7 if self._bpb.fat_bits == 12 else 0xFFF7
        seen: set[int] = set()
        cluster = start
        while True:
            if cluster < 2 or cluster >= self._bpb.cluster_count + 2:
                raise ImageError(f"invalid cluster number {cluster}")
            if cluster in seen:
                raise ImageError("cluster chain loops")
            seen.add(cluster)
            yield cluster
            nxt = self._next_cluster(cluster)
            if nxt >= end_of_chain:
                return
            if nxt == bad:
                raise ImageError("cluster chain hits a bad cluster")
            cluster = nxt

    def _read_cluster(self, cluster: int) -> bytes:
        offset = self._bpb.data_offset + (cluster - 2) * self._bpb.cluster_size
        data = self._payload[offset : offset + self._bpb.cluster_size]
        if len(data) < self._bpb.cluster_size:
            raise ImageError("image is truncated inside the data area")
        return data

    def read_file(self, entry: Entry) -> Iterator[bytes]:
        """Yield the file's contents in chunks."""
        remaining = entry.size
        if remaining == 0:
            return
        if entry._start_cluster < 2:
            raise ImageError(f"{entry.path}: nonzero size but no cluster")
        end_of_chain = 0xFF8 if self._bpb.fat_bits == 12 else 0xFFF8
        seen: set[int] = set()
        cluster = entry._start_cluster
        contiguous = False
        while remaining > 0:
            if cluster < 2 or cluster >= self._bpb.cluster_count + 2:
                raise ImageError(f"invalid cluster number {cluster}")
            if cluster in seen:
                raise ImageError(f"{entry.path}: cluster chain loops")
            if contiguous and self._next_cluster(cluster) != 0:
                raise ImageError(f"{entry.path}: cluster chain is too short")
            seen.add(cluster)
            chunk = self._read_cluster(cluster)[:remaining]
            remaining -= len(chunk)
            yield chunk
            if remaining <= 0:
                return
            if contiguous:
                cluster += 1
                continue
            nxt = self._next_cluster(cluster)
            if nxt >= end_of_chain or nxt < 2:
                # The chain ends before the file does.  Some disks
                # free the tail clusters in the FAT while the data
                # is still there contiguously; follow into free
                # clusters only, and give up if one is allocated.
                nxt = cluster + 1
                if (
                    nxt >= self._bpb.cluster_count + 2
                    or self._next_cluster(nxt) != 0
                ):
                    raise ImageError(
                        f"{entry.path}: cluster chain is too short"
                    )
                contiguous = True
            cluster = nxt

    # -- directory handling ------------------------------------------------

    def entries(self) -> list[Entry]:
        """All files and directories, parents before their contents."""
        root_size = self._bpb.root_dir_sectors * self._bpb.bytes_per_sector
        root = self._payload[
            self._bpb.root_dir_offset : self._bpb.root_dir_offset + root_size
        ]
        result: list[Entry] = []
        self._walk(root, "", result, set())
        return result

    def _walk(
        self,
        dir_data: bytes,
        prefix: str,
        result: list[Entry],
        visited_dirs: set[int],
    ) -> None:
        dir_data = _unshift_directory(dir_data)
        seen_names: dict[str, int] = {}
        lfn_parts: dict[int, str] = {}
        for offset in range(0, len(dir_data) - 31, 32):
            raw = dir_data[offset : offset + 32]
            first = raw[0]
            if first == 0x00:
                break
            if first == 0xE5:  # deleted
                lfn_parts.clear()
                continue
            attr = raw[11]
            if attr == _ATTR_LONG_NAME:
                self._collect_lfn(raw, lfn_parts)
                continue
            if attr & _ATTR_VOLUME_ID:
                lfn_parts.clear()
                continue

            if raw[0:8].rstrip(b" ") in (b".", b".."):
                lfn_parts.clear()
                continue
            name = self._entry_name(raw, lfn_parts)
            lfn_parts.clear()
            is_dir = bool(attr & _ATTR_DIRECTORY)
            start_cluster = _u16(raw, 26)
            size = _u32(raw, 28)
            if not self._entry_is_plausible(raw, is_dir, start_cluster, size):
                # Junk entry, e.g. a "directory" whose cluster holds
                # graphics data instead of entries.  Skip it rather
                # than failing the whole image.
                continue
            name = self._dedupe(name, seen_names)
            path = f"{prefix}{name}"
            entry = Entry(
                path=path,
                is_dir=is_dir,
                size=0 if is_dir else _u32(raw, 28),
                date_time=_dos_date_time(_u16(raw, 24), _u16(raw, 22)),
                read_only=bool(attr & _ATTR_READ_ONLY),
                _start_cluster=start_cluster,
            )
            result.append(entry)
            if is_dir and start_cluster >= 2:
                if start_cluster in visited_dirs:
                    # Cyclic or hard-linked directory (some disks
                    # build mazes this way): keep the entry, but do
                    # not descend again.
                    continue
                visited_dirs.add(start_cluster)
                sub = b"".join(
                    self._read_cluster(c) for c in self._cluster_chain(start_cluster)
                )
                self._walk(sub, path + "/", result, visited_dirs)

    def _entry_is_plausible(
        self, raw: bytes, is_dir: bool, start_cluster: int, size: int
    ) -> bool:
        name_bytes = raw[0:11]
        if name_bytes[0:8] == b"        ":
            # Blank-name placeholder entries reserve cluster space
            # on dual-format (PC-98/X68000) disks; not real files.
            return False
        if any(b < 0x20 or b == 0x7F for b in name_bytes[1:]):
            return False
        if name_bytes[0] < 0x20 and name_bytes[0] != 0x05:
            return False
        cluster_ok = 2 <= start_cluster < self._bpb.cluster_count + 2
        if is_dir:
            return start_cluster == 0 or cluster_ok
        if size > self._bpb.cluster_count * self._bpb.cluster_size:
            return False
        return cluster_ok or (size == 0 and start_cluster == 0)

    @staticmethod
    def _collect_lfn(raw: bytes, parts: dict[int, str]) -> None:
        seq = raw[0] & 0x1F
        chars = raw[1:11] + raw[14:26] + raw[28:32]
        text = chars.decode("utf-16-le", errors="replace")
        parts[seq] = text.split("\x00")[0].rstrip("\uffff")

    def _entry_name(self, raw: bytes, lfn_parts: dict[int, str]) -> str:
        if lfn_parts:
            name = "".join(lfn_parts[k] for k in sorted(lfn_parts))
            if name:
                return _sanitize(name)
        name_bytes = raw[0:8]
        if name_bytes[0] == 0x05:  # real first byte is 0xE5 (kanji)
            name_bytes = b"\xe5" + name_bytes[1:]
        name_bytes = name_bytes.rstrip(b" ")
        # TwentyOne 18.3 names: extra characters in the reserved
        # bytes.  Only trust them on 1024-byte-sector (Human68k)
        # images, when the 8-character field is completely full and
        # the extra bytes look like a Shift_JIS name fragment.
        if len(name_bytes) == 8 and self._bpb.bytes_per_sector == 1024:
            extra = raw[12:22].rstrip(b" \x00")
            if extra and all(0x20 <= b != 0x7F for b in extra):
                name_bytes += extra
        ext_bytes = raw[8:11].rstrip(b" ")
        name = name_bytes.decode("cp932", errors="replace")
        ext = ext_bytes.decode("cp932", errors="replace")
        if ext:
            name = f"{name}.{ext}"
        return _sanitize(name)

    @staticmethod
    def _dedupe(name: str, seen: dict[str, int]) -> str:
        key = name.casefold()
        count = seen.get(key, 0)
        seen[key] = count + 1
        if count == 0:
            return name
        stem, dot, ext = name.rpartition(".")
        if dot and stem:
            return f"{stem} ({count + 1}).{ext}"
        return f"{name} ({count + 1})"


def _is_dot_entry(raw: bytes, name: bytes) -> bool:
    return (
        len(raw) == 32
        and raw[0:8].rstrip(b" ") == name
        and raw[8:11] == b"   "
        and bool(raw[11] & _ATTR_DIRECTORY)
    )


def _unshift_directory(dir_data: bytes) -> bytes:
    """Recover directories whose entries are shifted by two bytes.

    Some disks (seen on Carrot Party Disk Magazine 18) store a
    directory's entries starting two bytes into the cluster, behind
    a junk prefix, which hides the whole directory from a normal
    reader.  Detect that by the '.' and '..' entries lining up at
    offset 2 instead of offset 0.
    """
    if (
        len(dir_data) >= 66
        and not _is_dot_entry(dir_data[0:32], b".")
        and _is_dot_entry(dir_data[2:34], b".")
        and _is_dot_entry(dir_data[34:66], b"..")
    ):
        return dir_data[2:]
    return dir_data


def _sanitize(name: str) -> str:
    cleaned = "".join(
        "_" if (ord(c) < 0x20 or c in '\\/:*?"<>|') else c for c in name
    )
    cleaned = cleaned.strip().rstrip(". ")
    return cleaned or "_"


def _dos_date_time(
    date: int, time: int
) -> tuple[int, int, int, int, int, int]:
    year = 1980 + ((date >> 9) & 0x7F)
    month = (date >> 5) & 0x0F
    day = date & 0x1F
    hour = (time >> 11) & 0x1F
    minute = (time >> 5) & 0x3F
    second = (time & 0x1F) * 2
    # Clamp to what ZIP (DOS time) can represent.
    year = min(max(year, 1980), 2107)
    month = min(max(month, 1), 12)
    day = min(max(day, 1), 31)
    hour = min(hour, 23)
    minute = min(minute, 59)
    second = min(second, 59)
    return (year, month, day, hour, minute, second)
