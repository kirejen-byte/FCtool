"""Grab a rectangle of the screen as raw pixels (for the overview scan).

Windows: plain GDI through ctypes - ``BitBlt`` from the screen DC into a
memory bitmap, then ``GetDIBits`` as top-down 32-bit BGRA. No PIL, no
PowerShell, no clipboard: the pixels go straight to the OCR engine and never
leave the process.

Coordinates are SCREEN pixels in the process's DPI context. FCTool declares
Per-Monitor-V2 awareness at startup (``fc_gui._apply_dpi_awareness``), so Tk's
``x_root``/``y_root`` and GDI agree on physical pixels, and a region picked
with :mod:`overview_scan_ui`'s overlay is captured exactly. Under the
``dpi_awareness = off`` escape hatch, both sides are virtualised together, so
they still agree.

What cannot be captured: an EVE client in EXCLUSIVE fullscreen (the desktop
DC does not see it). Windowed and borderless "fixed window" modes are fine,
which is what multiboxers run. :func:`grab` cannot detect the failure itself;
it returns a black frame. :func:`looks_blank` lets the caller say so instead
of reporting "no hostiles".

Elsewhere (a Linux/macOS source checkout used for development), ``grab``
falls back to ``PIL.ImageGrab`` when Pillow happens to be installed, and
otherwise raises :class:`CaptureError` with a sentence fit for the user.
"""
from __future__ import annotations

import sys


#: The one hint about EVE's display mode, for every capture button.
FULLSCREEN_TIP = ('EVE must run in "Fixed Window" or "Window Mode". '
                  '"Full Screen" cannot be captured.')


class CaptureError(RuntimeError):
    """The capture failed; the message is a user-facing sentence."""


_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN = 76, 77
_SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 78, 79
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_BI_RGB = 0
MAX_SIDE = 4096   # an overview never needs more; guards a garbage region


def virtual_screen() -> tuple[int, int, int, int]:
    """``(x, y, w, h)`` of the whole multi-monitor desktop."""
    if sys.platform == "win32":
        import ctypes
        gsm = ctypes.windll.user32.GetSystemMetrics
        return (gsm(_SM_XVIRTUALSCREEN), gsm(_SM_YVIRTUALSCREEN),
                gsm(_SM_CXVIRTUALSCREEN), gsm(_SM_CYVIRTUALSCREEN))
    return (0, 0, 0, 0)   # caller falls back to Tk's screen size


def clamp_region(region, screen=None) -> tuple[int, int, int, int] | None:
    """Validate an ``[x, y, w, h]`` (e.g. read back from config) and clip it to
    the virtual screen. ``None`` when it is unusable (too small, off-screen,
    wrong shape), so a stale region from a monitor that is gone asks the user
    to pick again instead of capturing nothing."""
    try:
        x, y, w, h = (int(v) for v in region)
    except (TypeError, ValueError):
        return None
    if screen and screen[2] > 0 and screen[3] > 0:
        sx, sy, sw, sh = screen
        x0, y0 = max(x, sx), max(y, sy)
        x1, y1 = min(x + w, sx + sw), min(y + h, sy + sh)
        x, y, w, h = x0, y0, x1 - x0, y1 - y0
    if w < 40 or h < 16 or w > MAX_SIDE or h > MAX_SIDE:
        return None
    return (x, y, w, h)


def grab(x: int, y: int, w: int, h: int) -> tuple[int, int, bytes]:
    """``(w, h, pixels)``: top-down rows of BGRA bytes (``w * h * 4``)."""
    if w <= 0 or h <= 0:
        raise CaptureError("The capture region is empty.")
    if sys.platform == "win32":
        return _grab_gdi(x, y, w, h)
    return _grab_pil(x, y, w, h)


def _grab_gdi(x, y, w, h):
    import ctypes
    from ctypes import wintypes

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    user32.GetDC.restype = wintypes.HDC
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, ctypes.c_int, wintypes.HDC,
                             ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                                wintypes.UINT, ctypes.c_void_p,
                                ctypes.c_void_p, wintypes.UINT]
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    screen_dc = user32.GetDC(None)
    if not screen_dc:
        raise CaptureError("Windows refused access to the screen (GetDC).")
    mem_dc = bmp = old = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        bmp = gdi32.CreateCompatibleBitmap(screen_dc, w, h)
        if not mem_dc or not bmp:
            raise CaptureError("Could not allocate a capture bitmap.")
        old = gdi32.SelectObject(mem_dc, bmp)
        if not gdi32.BitBlt(mem_dc, 0, 0, w, h, screen_dc, x, y, _SRCCOPY):
            raise CaptureError("Screen copy failed (BitBlt).")
        info = BITMAPINFOHEADER()
        info.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.biWidth, info.biHeight = w, -h    # negative height = top-down rows
        info.biPlanes, info.biBitCount = 1, 32
        info.biCompression = _BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        if gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(info),
                           _DIB_RGB_COLORS) != h:
            raise CaptureError("Reading the captured pixels failed (GetDIBits).")
        return w, h, buf.raw
    finally:
        if mem_dc and old:
            gdi32.SelectObject(mem_dc, old)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)


def _grab_pil(x, y, w, h):
    try:
        from PIL import ImageGrab
    except ImportError as exc:
        raise CaptureError("Screen capture is only built in on Windows "
                           "(install Pillow to capture on this system).") from exc
    try:
        img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
    except Exception as exc:  # X server refused, Wayland, ...
        raise CaptureError(f"Screen capture failed ({type(exc).__name__}).") from exc
    return img.width, img.height, img.convert("RGBA").tobytes("raw", "BGRA")


def to_rgb(w: int, h: int, bgra: bytes):
    """BGRA bytes -> ``HxWx3`` uint8 RGB ``numpy`` array."""
    import numpy as np
    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
    return np.ascontiguousarray(arr[:, :, 2::-1])


def looks_blank(rgb) -> bool:
    """True for a (near-)uniform frame: what an exclusive-fullscreen client,
    a minimised client or a locked screen gives instead of an overview."""
    # Per channel: a uniform COLOURED frame (a solid desktop) still has a large
    # std across its three channels, but none within any one of them.
    return float(rgb.reshape(-1, rgb.shape[-1]).std(axis=0).max()) < 2.0
