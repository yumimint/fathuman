dim2zip / fathuman
==================

![Project status](https://img.shields.io/badge/Project%20status-Beta-blue.svg)

About
-----

A tool for handling Human68k (Sharp X68000) FAT12/FAT16 disk images.

The main tool is **dim2zip**, a dependency-free Python program that
converts a DIM (or XDF) disk image into a ZIP archive. It preserves
the directory structure (including empty directories), converts
Shift_JIS file names to UTF-8 — including TwentyOne 18.3-character
names — and keeps file timestamps. Deleted files are skipped;
hidden and system files are included. Both DOS-style and
Human68k-style (big-endian) and 2HDE boot sector BPBs are
understood, so 1.44 MB (2HS/2HDE) images work too, as do disks
with cyclic directory links or directory entries shifted by two
bytes. Disks in custom non-FAT formats (many game data disks)
cannot be converted.

Usage (Python / uv)
-------------------

```
uv run dim2zip <image.dim> [<image2.dim> ...]
```

Each image becomes a ZIP file in the current directory, named after
the image. An existing output file is not overwritten unless
`--force` is given. XDF images (no DIM header) are accepted as well.

Options:

- `-o OUTPUT` — output ZIP file (single input only)
- `--onezip DEST` — combine all inputs into one ZIP, each under a
  folder named after the image
- `--rex PATTERN` — only include files whose path matches the
  regular expression
- `--list` — list the files in each image instead of writing ZIPs
  (`--test` is kept as an alias)
- `--skip-errors` — skip unreadable images with a warning instead of
  stopping; errors always name the image that failed
- `--check` — verify that images can be read fully, without writing
  ZIPs; directories are searched recursively for `.dim`/`.xdf`
  images, each is reported as `OK`/`NG` with a summary at the end
  (exit code 1 if any fail). Add `-q` to only report failures

The Python version is a rewrite of the original C implementation
(`main.c` plus the elm-chan FatFS library), which is still in the
repository for reference until the Python version is verified on
real images.

Legacy C version
----------------

The C version can list and extract files from XDF and DIM images:

```
Usage: ./fathuman <action> <file> [<arguments>]
Actions:
        list     - List all the files (recursively)
        copyout - extract one file, specify as third argument
```

### Using in Midnight Commander (mc)

Add the executable (or create a link) in /usr/lib/mc/extfs.d/.
Add the following line to /etc/mc/mc.ext or ~/.config/mc/mc.ext
```
  regex/\.(xdf|dim|XDF|DIM)$
  	Open=%cd %p/fathuman://
```

Restart mc and you should now be able to just tap enter on dim and xdf files to view their content.

Licensing
---------

Please see the LICENSE file for more information.

Contributing
------------

If you would like to improve or contribute to this project, I highly encourage you to submit pull requests instead of maintaining your own fork. This way, it is less confusing for users. I will do my best to include your patches.
