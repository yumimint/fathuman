"""dim2zip: convert Human68k DIM/XDF disk images to ZIP archives."""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path

from .image import FatImage, ImageError


def _write_entries(
    archive: zipfile.ZipFile,
    image: FatImage,
    rex: re.Pattern[str] | None,
    prefix: str,
) -> int:
    file_count = 0
    for entry in image.entries():
        if entry.is_dir:
            if rex is not None:
                continue  # filtered output keeps only matching files
        elif rex is not None and rex.search(entry.path) is None:
            continue
        info = zipfile.ZipInfo(
            prefix + entry.path + ("/" if entry.is_dir else ""),
            date_time=entry.date_time,
        )
        info.create_system = 3  # Unix, so external_attr applies
        info.compress_type = zipfile.ZIP_DEFLATED
        if entry.is_dir:
            info.external_attr = (0o40755 << 16) | 0x10
            archive.writestr(info, b"")
        else:
            mode = 0o100444 if entry.read_only else 0o100644
            info.external_attr = mode << 16
            with archive.open(info, "w") as dest:
                for chunk in image.read_file(entry):
                    dest.write(chunk)
            file_count += 1
    return file_count


def _write_zip(output_path: Path, force: bool, fill) -> int:
    if output_path.exists() and not force:
        raise FileExistsError(
            f"{output_path} already exists (use --force to overwrite)"
        )
    # Write to a temporary file first so a corrupt image never
    # leaves a half-written ZIP behind.
    fd, tmp_name = tempfile.mkstemp(
        dir=output_path.parent, prefix=output_path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as tmp:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
                count = fill(archive)
        os.replace(tmp_name, output_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return count


def convert(
    input_path: Path,
    output_path: Path,
    *,
    force: bool = False,
    rex: re.Pattern[str] | None = None,
) -> int:
    """Write one image's files to output_path.  Returns the file count."""
    image = FatImage(input_path.read_bytes())
    return _write_zip(
        output_path, force, lambda arc: _write_entries(arc, image, rex, "")
    )


def convert_onezip(
    input_paths: Sequence[Path],
    output_path: Path,
    *,
    force: bool = False,
    rex: re.Pattern[str] | None = None,
) -> int:
    """Combine several images into one ZIP, each under its own folder."""
    images = [(p, FatImage(p.read_bytes())) for p in input_paths]

    def fill(archive: zipfile.ZipFile) -> int:
        return sum(
            _write_entries(archive, image, rex, f"{path.stem}/")
            for path, image in images
        )

    return _write_zip(output_path, force, fill)


def _list(input_path: Path, rex: re.Pattern[str] | None) -> None:
    image = FatImage(input_path.read_bytes())
    for entry in image.entries():
        if rex is not None and rex.search(entry.path) is None:
            continue
        kind = "d" if entry.is_dir else "-"
        y, mo, d, h, mi, s = entry.date_time
        print(
            f"{kind} {entry.size:10d} "
            f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d} {entry.path}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dim2zip",
        description=(
            "Convert Human68k (X68000) DIM or XDF disk images to ZIP "
            "archives, preserving directories, Shift_JIS file names "
            "(including TwentyOne 18.3 names) and timestamps."
        ),
    )
    parser.add_argument(
        "input", type=Path, nargs="+", help="DIM/XDF disk image(s)"
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="output ZIP file (single input only; "
        "default: input name with .zip suffix, in the current directory)",
    )
    parser.add_argument(
        "--onezip",
        type=Path,
        metavar="DEST",
        help="combine all inputs into a single ZIP file, "
        "each under a folder named after the image",
    )
    parser.add_argument(
        "--rex",
        type=str,
        help="only include files whose path matches this regular expression",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="list the files in each image instead of writing ZIP files",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="overwrite output files if they exist",
    )
    args = parser.parse_args(argv)

    if args.output is not None and len(args.input) > 1:
        parser.error("--output can only be used with a single input")
    if args.output is not None and args.onezip is not None:
        parser.error("--output and --onezip cannot be used together")
    rex = re.compile(args.rex, re.IGNORECASE) if args.rex else None

    try:
        if args.test:
            for input_path in args.input:
                _list(input_path, rex)
        elif args.onezip is not None:
            count = convert_onezip(
                args.input, args.onezip, force=args.force, rex=rex
            )
            print(f"{args.onezip}: {count} file(s)")
        else:
            for input_path in args.input:
                output = args.output or Path(input_path.name).with_suffix(
                    ".zip"
                )
                count = convert(
                    input_path, output, force=args.force, rex=rex
                )
                print(f"{output}: {count} file(s)")
    except (OSError, ImageError) as exc:
        print(f"dim2zip: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
