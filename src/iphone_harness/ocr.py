"""Run local Tesseract and return OCR boxes in iOS points."""

import csv
import io
import os
import shutil
import subprocess

from PIL import Image

from .wda import WDAError


def _box(text, confidence, bounds, scale, kind):
    x, y, w, h = bounds
    sx, sy = scale
    return {"text": text, "confidence": confidence, "source": "ocr", "kind": kind,
            "x": (x + w / 2) * sx, "y": (y + h / 2) * sy, "w": w * sx, "h": h * sy}


def ocr_png(png: bytes, screen_info: dict, *, required: bool = True, binary: str | None = None,
            timeout: float = 15) -> list[dict]:
    executable = binary or os.getenv("IPHONE_HARNESS_TESSERACT") or "tesseract"
    if shutil.which(executable) is None:
        if not required:
            return []
        raise WDAError("Tesseract is unavailable. Install tesseract and English language data "
                       "or set IPHONE_HARNESS_TESSERACT to its executable.")
    try:
        result = subprocess.run([executable, "stdin", "stdout", "--psm", "11", "tsv"],
                                input=png, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if not required:
            return []
        raise WDAError("Could not run local Tesseract OCR") from exc
    if result.returncode:
        if not required:
            return []
        raise WDAError("Tesseract OCR failed. Check that its English language data is installed.")

    with Image.open(io.BytesIO(png)) as image:
        size = screen_info["screenSize"]
        scale = (size["width"] / image.width, size["height"] / image.height)
    rows = csv.DictReader(io.StringIO(result.stdout.decode("utf-8", errors="replace")),
                          delimiter="\t", quoting=csv.QUOTE_NONE)
    blocks = {}
    for row in rows:
        if row.get("level") != "5" or not (text := (row.get("text") or "").strip()):
            continue
        try:
            confidence = float(row["conf"]) / 100
            rect = tuple(int(row[key]) for key in ("left", "top", "width", "height"))
            key = tuple(row[name] for name in ("page_num", "block_num", "par_num", "line_num"))
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= confidence <= 1 and rect[2] > 0 and rect[3] > 0:
            blocks.setdefault(key, []).append((text, confidence, rect))

    boxes = []
    for words in blocks.values():
        if len(words) > 1:
            left = min(rect[0] for _, _, rect in words)
            top = min(rect[1] for _, _, rect in words)
            right = max(rect[0] + rect[2] for _, _, rect in words)
            bottom = max(rect[1] + rect[3] for _, _, rect in words)
            boxes.append(_box(" ".join(text for text, _, _ in words),
                              sum(conf for _, conf, _ in words) / len(words),
                              (left, top, right - left, bottom - top), scale, "line"))
        boxes.extend(_box(text, confidence, rect, scale, "word") for text, confidence, rect in words)
    return boxes
