"""Overview-scan OCR engine: PP-OCRv6 tiny text detection + recognition.

Reads a screenshot of the EVE overview (an RGB ``numpy`` array) and returns
every line of text on it with its box. It knows nothing about overviews,
ships or pilots: ``overview_scan`` turns these lines into a table.

Dependencies are deliberately ``numpy`` + ``onnxruntime`` and NOTHING else:

* **No OpenCV.** Every PaddleOCR wrapper (RapidOCR, onnxocr, ...) pulls in
  ``opencv-python`` (~60 MB) for two jobs: image resizing and turning the
  detector's probability map into boxes. Resizing is a 20-line bilinear
  numpy function (:func:`resize_bilinear`). The box step uses projections
  instead of contour tracing, which is exactly right for an overview: its text
  is axis-aligned, one line per row, so a row band is found by projecting the
  map onto Y and its cells by projecting each band onto X. A general-purpose
  contour tracer would buy nothing here but 60 MB.
* **No PIL at runtime.** The capture layer hands over raw pixels already.
* **Both imports are LAZY** (inside :class:`OcrEngine`), so FCTool's boot and
  every non-OCR code path never load the ~30 MB onnxruntime DLLs.

The models (``assets/ocr``, ~6.3 MB, Apache-2.0, see ``NOTICE.txt``):

* ``det.onnx`` - DB text detector. Input BGR, ImageNet mean/std, sides a
  multiple of 32. Output: a 1-channel text-probability map the input's size.
* ``rec.onnx`` - CTC recognizer. Input BGR scaled to ``(x/255-0.5)/0.5``,
  height 48, any width. Output ``[N, T, C]`` with class 0 the CTC blank,
  classes ``1..len(dict)`` the dict characters and the last class a space.

The overview's font is small (11-13 px), so the detector runs on a 2x
upscale; at 1x it misses short cells like "Eagle". Measured on synthetic
overviews (four fonts, 10-13 px, red hostile-row backgrounds): ship types
~99% exact, pilot names ~95% exact, ~0.3 s for a 14-row capture on one CPU
core. The misses are near-misses ("Ixi" for "Ixxi"), which is why
``overview_scan`` fuzzy-matches ships against the type catalogue and merges
near-identical pilot names instead of trusting the text verbatim.

A folder ``assets/ocr`` in :func:`app_path.app_dir` holding all three files
overrides the bundled models (see :func:`models_dir`), so a user can drop in
the larger PP-OCRv6 "small" pair without a rebuild.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass

MODEL_FILES = ("det.onnx", "rec.onnx", "dict.txt")
MODELS_SUBDIR = ("assets", "ocr")

# Detector: DB post-process thresholds from the model's own inference.yml.
_DET_THRESH = 0.2       # pixel is "text" above this probability
_DET_BOX_THRESH = 0.4   # a box is kept if its mean text probability is above this
_DET_UNCLIP = 1.4       # DB unclip ratio: the map is a SHRUNK kernel of the text
_DET_SCALE = 2.0        # upscale before detection (overview fonts are tiny)
_DET_MAX_SIDE = 2400    # ... but never feed the detector more than this
_REC_HEIGHT = 48
_REC_BATCH = 16


@dataclass(frozen=True)
class OcrLine:
    """One detected line of text, in source-image pixel coordinates."""
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    conf: float   # mean per-character recognizer probability, 0..1

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


class OcrUnavailable(RuntimeError):
    """OCR cannot run: a dependency or a model file is missing. The message is
    a sentence fit to show the user as-is."""


def models_dir() -> str | None:
    """The folder to load models from, or ``None`` when no complete set exists.

    The writable app dir wins over the bundle, but only when it holds ALL
    three files: a lone ``rec.onnx`` next to the exe paired with the bundled
    dict would decode every character wrong, silently.
    """
    from app_path import app_dir, bundle_dir
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (app_dir(), bundle_dir(), here):
        d = os.path.join(base, *MODELS_SUBDIR)
        if all(os.path.isfile(os.path.join(d, f)) for f in MODEL_FILES):
            return d
    return None


def resize_bilinear(img, new_h: int, new_w: int):
    """Bilinear resize of an ``HxW`` or ``HxWxC`` array to float32 (half-pixel
    centres, the cv2.INTER_LINEAR convention the models were trained with)."""
    import numpy as np
    h, w = img.shape[:2]
    src = img.astype(np.float32, copy=False)
    if (h, w) == (new_h, new_w):
        return src
    flat = src.ndim == 2
    if flat:
        src = src[:, :, None]
    ys = np.clip((np.arange(new_h) + 0.5) * (h / new_h) - 0.5, 0, h - 1)
    xs = np.clip((np.arange(new_w) + 0.5) * (w / new_w) - 0.5, 0, w - 1)
    y0 = np.floor(ys).astype(np.intp)
    x0 = np.floor(xs).astype(np.intp)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    wy = (ys - y0).astype(np.float32)[:, None, None]
    wx = (xs - x0).astype(np.float32)[None, :, None]
    top = src[y0][:, x0] * (1 - wx) + src[y0][:, x1] * wx
    bot = src[y1][:, x0] * (1 - wx) + src[y1][:, x1] * wx
    out = top * (1 - wy) + bot * wy
    return out[:, :, 0] if flat else out


def _runs(mask_1d):
    """``[(start, end_inclusive), ...]`` of the True runs in a 1-D bool array."""
    import numpy as np
    idx = np.flatnonzero(mask_1d)
    if idx.size == 0:
        return []
    cut = np.flatnonzero(np.diff(idx) > 1)
    starts = np.concatenate(([idx[0]], idx[cut + 1]))
    ends = np.concatenate((idx[cut], [idx[-1]]))
    return list(zip(starts.tolist(), ends.tolist()))


def boxes_from_probability(prob, thresh: float = _DET_THRESH,
                           box_thresh: float = _DET_BOX_THRESH,
                           unclip: float = _DET_UNCLIP):
    """DB post-process by projection: ``[(x0, y0, x1, y1, score), ...]`` in
    probability-map pixels, already unclipped (grown back from the shrunk
    kernel by DB's ``area * ratio / perimeter``).

    Order: row band by row band; within a band top-to-bottom, then
    left-to-right. A cell column holding several vertical runs (its band was
    bridged by a taller blob in another column) yields one box PER run, so two
    stacked text lines never reach the recognizer as one crop."""
    binary = prob > thresh
    h, w = binary.shape
    out = []
    for r0, r1 in _runs(binary.any(axis=1)):
        band = binary[r0:r1 + 1]
        found = []
        for c0, c1 in _runs(band.any(axis=0)):
            cell = band[:, c0:c1 + 1]
            for a, b in _runs(cell.any(axis=1)):
                y0, y1 = r0 + a, r0 + b
                region = binary[y0:y1 + 1, c0:c1 + 1]
                score = float(prob[y0:y1 + 1, c0:c1 + 1][region].mean())
                bw, bh = c1 - c0 + 1, y1 - y0 + 1
                if score < box_thresh or bh < 2 or bw < 2:
                    continue
                d = bw * bh * unclip / (2.0 * (bw + bh))
                found.append(((y0, c0), (
                    max(0.0, c0 - d), max(0.0, y0 - d),
                    min(float(w), c1 + 1 + d), min(float(h), y1 + 1 + d),
                    score)))
        found.sort(key=lambda kv: kv[0])
        out.extend(box for _key, box in found)
    return out


def ctc_decode(probs, charset):
    """Greedy CTC decode of one ``[T, C]`` row -> ``(text, mean confidence)``.

    ``charset[0]`` is the blank. A repeat collapses only when it is unbroken
    (``a a`` -> ``a``; ``a <blank> a`` -> ``aa``), which is what makes
    "Ixxi" decodable at all."""
    import numpy as np
    idx = probs.argmax(axis=1)
    best = probs.max(axis=1)
    chars, confs, prev = [], [], -1
    for i, p in zip(idx.tolist(), best.tolist()):
        if i != prev and i != 0 and i < len(charset):
            chars.append(charset[i])
            confs.append(p)
        prev = i
    return "".join(chars), (float(np.mean(confs)) if confs else 0.0)


class OcrEngine:
    """Loads the two ONNX sessions once; :meth:`read` is thread-safe (an
    onnxruntime ``InferenceSession.run`` may be called concurrently)."""

    def __init__(self, directory: str | None = None):
        try:
            import numpy  # noqa: F401
            import onnxruntime as ort
        except ImportError as exc:   # source checkout without the extras
            raise OcrUnavailable(
                "Overview scan needs the numpy and onnxruntime packages "
                f"({exc.name or exc} is not installed).") from exc
        directory = directory or models_dir()
        if not directory:
            raise OcrUnavailable(
                "Overview scan's OCR models are missing (assets/ocr: "
                + ", ".join(MODEL_FILES) + ").")
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        # No memory arena: the arena keeps the largest buffers it ever saw, so
        # one big capture left ~200-450 MB resident for the rest of the
        # session (measured). Without it a typical capture retains ~25 MB, at
        # ~10-15% more time per read (~0.2 s -> ~0.23 s). That is a good trade
        # on a PC that is also running EVE clients.
        opts.enable_cpu_mem_arena = False
        # One scan is a burst of small inferences on the user's gaming PC: two
        # threads keep it well under a second without competing with the client.
        opts.intra_op_num_threads = 2
        providers = ["CPUExecutionProvider"]
        self._det = ort.InferenceSession(
            os.path.join(directory, "det.onnx"), opts, providers=providers)
        self._rec = ort.InferenceSession(
            os.path.join(directory, "rec.onnx"), opts, providers=providers)
        with open(os.path.join(directory, "dict.txt"), encoding="utf-8") as f:
            chars = [ln.rstrip("\r\n") for ln in f]
        self.charset = ["<blank>"] + chars + [" "]
        self.directory = directory

    # -- detection -------------------------------------------------------
    def detect(self, rgb):
        """Text boxes ``[(x0, y0, x1, y1, score), ...]`` in ``rgb`` pixels."""
        import numpy as np
        h, w = rgb.shape[:2]
        scale = min(_DET_SCALE, _DET_MAX_SIDE / max(h, w, 1))
        nh = max(32, int(round(h * scale / 32.0)) * 32)
        nw = max(32, int(round(w * scale / 32.0)) * 32)
        img = resize_bilinear(rgb[:, :, ::-1], nh, nw) * (1.0 / 255.0)
        img -= np.array([0.485, 0.456, 0.406], dtype=np.float32)
        img /= np.array([0.229, 0.224, 0.225], dtype=np.float32)
        x = np.ascontiguousarray(img.transpose(2, 0, 1)[None], dtype=np.float32)
        prob = self._det.run(None, {self._det.get_inputs()[0].name: x})[0][0, 0]
        sy, sx = h / float(nh), w / float(nw)
        return [(x0 * sx, y0 * sy, x1 * sx, y1 * sy, s)
                for x0, y0, x1, y1, s in boxes_from_probability(prob)]

    # -- recognition -----------------------------------------------------
    def recognize(self, rgb, boxes):
        """``[(text, conf), ...]`` for each box, in order."""
        import numpy as np
        crops = []
        for x0, y0, x1, y1, *_ in boxes:
            c = rgb[int(y0):int(np.ceil(y1)), int(x0):int(np.ceil(x1)), ::-1]
            crops.append(c if c.size else None)
        results: list[tuple[str, float]] = [("", 0.0)] * len(crops)
        # Batch similar widths together so padding stays small.
        order = sorted((i for i, c in enumerate(crops) if c is not None),
                       key=lambda i: crops[i].shape[1] / crops[i].shape[0])
        name = self._rec.get_inputs()[0].name
        for start in range(0, len(order), _REC_BATCH):
            chunk = order[start:start + _REC_BATCH]
            scaled = []
            for i in chunk:
                ch, cw = crops[i].shape[:2]
                nw = max(8, int(round(cw * _REC_HEIGHT / float(ch))))
                scaled.append(resize_bilinear(crops[i], _REC_HEIGHT, nw)
                              * (2.0 / 255.0) - 1.0)
            width = max(s.shape[1] for s in scaled)
            batch = np.zeros((len(scaled), 3, _REC_HEIGHT, width), np.float32)
            for k, s in enumerate(scaled):
                batch[k, :, :, :s.shape[1]] = s.transpose(2, 0, 1)
            out = self._rec.run(None, {name: batch})[0]
            for k, i in enumerate(chunk):
                results[i] = ctc_decode(out[k], self.charset)
        return results

    def read(self, rgb) -> list[OcrLine]:
        """Detect + recognize. ``rgb``: ``HxWx3`` uint8. Empty text dropped."""
        boxes = self.detect(rgb)
        lines = []
        for (x0, y0, x1, y1, _s), (text, conf) in zip(
                boxes, self.recognize(rgb, boxes)):
            text = text.strip()
            if text:
                lines.append(OcrLine(x0, y0, x1, y1, text, conf))
        lines.sort(key=lambda ln: (ln.y0, ln.x0))
        return lines


_engine: OcrEngine | None = None
_engine_lock = threading.Lock()


def shared_engine() -> OcrEngine:
    """The process-wide engine, built on first use (~0.2 s). Raises
    :class:`OcrUnavailable` with a user-facing sentence when it cannot run."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = OcrEngine()
        return _engine
