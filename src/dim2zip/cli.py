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


def _load(input_path: Path) -> FatImage:
    try:
        return FatImage(input_path.read_bytes())
    except ImageError as exc:
        raise ImageError(f"{input_path}: {exc}") from exc


def _validate(input_path: Path, image: FatImage) -> int:
    """Check that every entry and file chain can be read.

    Returns the number of files in the image.
    """
    file_count = 0
    try:
        for entry in image.entries():
            if not entry.is_dir:
                for _ in image.read_file(entry):
                    pass
                file_count += 1
    except ImageError as exc:
        raise ImageError(f"{input_path}: {exc}") from exc
    return file_count


def check_image(input_path: Path) -> int:
    """Verify one image can be read fully.  Returns the file count."""
    return _validate(input_path, _load(input_path))


def _expand_inputs(inputs: Sequence[Path]) -> list[Path]:
    """Expand directories to the DIM/XDF images under them."""
    expanded: list[Path] = []
    for path in inputs:
        if path.is_dir():
            expanded.extend(
                sorted(
                    p
                    for p in path.rglob("*")
                    if p.is_file() and p.suffix.lower() in (".dim", ".xdf")
                )
            )
        else:
            expanded.append(path)
    return expanded


def _write_entries(
    archive: zipfile.ZipFile,
    image: FatImage,
    rex: re.Pattern[str] | None,
    prefix: str,
    source: Path,
) -> int:
    file_count = 0
    try:
        entries = image.entries()
    except ImageError as exc:
        raise ImageError(f"{source}: {exc}") from exc
    for entry in entries:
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
                try:
                    for chunk in image.read_file(entry):
                        dest.write(chunk)
                except ImageError as exc:
                    raise ImageError(f"{source}: {exc}") from exc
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
    image = _load(input_path)
    return _write_zip(
        output_path,
        force,
        lambda arc: _write_entries(arc, image, rex, "", input_path),
    )


def convert_onezip(
    input_paths: Sequence[Path],
    output_path: Path,
    *,
    force: bool = False,
    rex: re.Pattern[str] | None = None,
    skip_errors: bool = False,
) -> int:
    """Combine several images into one ZIP, each under its own folder.

    With skip_errors, unreadable images are reported on stderr and
    left out; an error is raised only if no image could be read.
    """
    images = []
    for path in input_paths:
        try:
            image = _load(path)
            if skip_errors:
                _validate(path, image)
        except (OSError, ImageError) as exc:
            if not skip_errors:
                raise
            print(f"dim2zip: skipping {exc}", file=sys.stderr)
            continue
        images.append((path, image))
    if not images:
        raise ImageError("no readable images")

    def fill(archive: zipfile.ZipFile) -> int:
        return sum(
            _write_entries(archive, image, rex, f"{path.stem}/", path)
            for path, image in images
        )

    return _write_zip(output_path, force, fill)


def _list(input_path: Path, rex: re.Pattern[str] | None) -> None:
    image = _load(input_path)
    try:
        entries = image.entries()
    except ImageError as exc:
        raise ImageError(f"{input_path}: {exc}") from exc
    for entry in entries:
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
        "--list",
        "--test",
        dest="list",
        action="store_true",
        help="list the files in each image instead of writing ZIP files",
    )
    parser.add_argument(
        "--skip-errors",
        action="store_true",
        help="skip unreadable images with a warning instead of stopping",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="check that each image can be read fully, without "
        "writing ZIP files; directories are searched recursively "
        "for .dim/.xdf images",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="with --check, only report images that fail",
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
    if args.check and (
        args.list or args.onezip is not None or args.output is not None
    ):
        parser.error("--check cannot be used with --list/--onezip/--output")
    if args.quiet and not args.check:
        parser.error("--quiet can only be used with --check")
    rex = re.compile(args.rex, re.IGNORECASE) if args.rex else None

    if args.check:
        paths = _expand_inputs(args.input)
        if not paths:
            print("dim2zip: no images found", file=sys.stderr)
            return 1
        failed = 0
        for path in paths:
            try:
                count = check_image(path)
            except (OSError, ImageError) as exc:
                failed += 1
                print(f"NG {exc}")
            else:
                if not args.quiet:
                    print(f"OK {path} ({count} file(s))")
        print(
            f"checked {len(paths)} image(s): "
            f"{len(paths) - failed} ok, {failed} failed"
        )
        return 1 if failed else 0

    try:
        if args.onezip is not None and not args.list:
            count = convert_onezip(
                args.input,
                args.onezip,
                force=args.force,
                rex=rex,
                skip_errors=args.skip_errors,
            )
            print(f"{args.onezip}: {count} file(s)")
            return 0
        succeeded = 0
        for input_path in args.input:
            try:
                if args.list:
                    _list(input_path, rex)
                else:
                    output = args.output or Path(
                        input_path.name
                    ).with_suffix(".zip")
                    count = convert(
                        input_path, output, force=args.force, rex=rex
                    )
                    print(f"{output}: {count} file(s)")
            except (OSError, ImageError) as exc:
                if not args.skip_errors:
                    raise
                print(f"dim2zip: skipping {exc}", file=sys.stderr)
                continue
            succeeded += 1
        if succeeded == 0:
            print("dim2zip: no readable images", file=sys.stderr)
            return 1
    except (OSError, ImageError) as exc:
        print(f"dim2zip: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
