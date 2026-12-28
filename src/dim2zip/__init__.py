"""dim2zip: Human68k DIM/XDF disk image to ZIP converter."""

from .image import Entry, FatImage, ImageError

__all__ = ["Entry", "FatImage", "ImageError"]
__version__ = "0.1.0"
