"""Screenshots that already exist: image files and the clipboard.

The overview scan reads live captures (``screen_capture``) AND screenshots a
scout took earlier or shared: a Win+Shift+S snip on the clipboard, or a PNG /
JPEG / WebP saved from EVE or from Discord. Decoding those formats is
Pillow's job. It is imported lazily (only when the user opens or pastes an
image), so nothing else in FCTool pays for it.

Everything returns an ``HxWx3`` uint8 RGB ``numpy`` array, the same shape
``overview_ocr`` reads, or raises :class:`ImageSourceError` with a sentence
fit to show the user.
"""
from __future__ import annotations

import os

IMAGE_TYPES = (("Images", "*.png *.jpg *.jpeg *.webp *.bmp *.gif"),
               ("All files", "*.*"))
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
MAX_PIXELS = 40_000_000     # ~ 8K x 5K: anything bigger is not a screenshot


class ImageSourceError(RuntimeError):
    """The image could not be read; the message is user-facing."""


def _pil():
    try:
        from PIL import Image
    except ImportError as exc:
        raise ImageSourceError("Reading screenshot files needs the Pillow "
                               "package, which is not installed.") from exc
    return Image


def _to_rgb(img):
    import numpy as np
    if img.width * img.height > MAX_PIXELS:
        raise ImageSourceError("That image is too large to be a screenshot.")
    return np.asarray(img.convert("RGB"), dtype=np.uint8).copy()


def load_image_file(path: str):
    """Decode ``path`` -> RGB array."""
    Image = _pil()
    try:
        with Image.open(path) as img:
            img.seek(0)            # first frame of an animated GIF / WebP
            return _to_rgb(img)
    except ImageSourceError:
        raise
    except FileNotFoundError as exc:
        raise ImageSourceError("That file no longer exists.") from exc
    except Exception as exc:   # PIL.UnidentifiedImageError, truncated files, ...
        raise ImageSourceError(
            f"Could not read {os.path.basename(path)} as an image "
            f"({type(exc).__name__}).") from exc


def clipboard_image():
    """The clipboard's image as RGB, or ``None`` when it holds no image.

    A snip (Win+Shift+S, PrintScreen) is a bitmap on the clipboard. A file
    copied in Explorer arrives as a list of paths: the first image file in it
    is used."""
    try:
        from PIL import ImageGrab
    except ImportError as exc:
        raise ImageSourceError("Pasting screenshots needs the Pillow package, "
                               "which is not installed.") from exc
    try:
        content = ImageGrab.grabclipboard()
    except Exception:
        return None   # no clipboard tool (Linux), clipboard busy, ...
    if content is None:
        return None
    if isinstance(content, list):
        for path in content:
            if str(path).lower().endswith(_IMAGE_EXTS):
                return load_image_file(path)
        return None
    return _to_rgb(content)


def photo_for(rgb, max_w: int, max_h: int):
    """``(ImageTk.PhotoImage, scale)``: ``rgb`` shrunk to fit ``max_w x max_h``
    for display (never enlarged). ``scale`` maps display -> image pixels."""
    import tkinter as tk
    Image = _pil()
    img = Image.fromarray(rgb)
    scale = max(img.width / max(1, max_w), img.height / max(1, max_h), 1.0)
    if scale > 1.0:
        img = img.resize((max(1, int(img.width / scale)),
                          max(1, int(img.height / scale))), Image.LANCZOS)
    # Binary PPM straight into Tk's own photo reader: no PIL.ImageTk, whose
    # Tk glue is missing from some Pillow builds (Debian splits it out).
    ppm = b"P6 %d %d 255\n" % (img.width, img.height) + img.convert("RGB").tobytes()
    return tk.PhotoImage(data=ppm, format="PPM"), scale
