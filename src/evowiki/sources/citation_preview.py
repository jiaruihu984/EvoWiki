"""Paragraph previews from the stored layout's normalized, top-left page coordinates."""

import io
import math
from pathlib import Path

from PIL import Image

from evowiki.sources.document import BBox
from evowiki.sources.parse_pdf import render_pages


def crop_passage(pdf: bytes | Path, page: int, bbox: BBox) -> bytes:
    """Render using the existing serialized PDFium path (including intrinsic rotation).

    Keep a column's width when known. An unusable horizontal extent expands to the page
    width; a missing vertical extent is an error rather than an unrelated full-page image.
    """
    x0, y0, x1, y1 = bbox
    if not all(math.isfinite(v) for v in (y0, y1)) or not 0 <= y0 < y1 <= 1:
        raise ValueError("无法读取原文位置")
    if not all(math.isfinite(v) for v in (x0, x1)) or not 0 <= x0 < x1 <= 1:
        x0, x1 = 0, 1
    data = pdf.read_bytes() if isinstance(pdf, Path) else pdf
    png = render_pages(data, [page])[0]
    with Image.open(io.BytesIO(png)) as image:
        w, h = image.size
        pad = 12
        box = (max(0, math.floor(x0 * w) - pad), max(0, math.floor(y0 * h) - pad),
               min(w, math.ceil(x1 * w) + pad), min(h, math.ceil(y1 * h) + pad))
        with image.crop(box) as crop:
            out = io.BytesIO()
            crop.save(out, format="PNG")
            return out.getvalue()
