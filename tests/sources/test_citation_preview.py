import io
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageChops
from reportlab.pdfgen import canvas

from evowiki.sources.citation_preview import crop_passage
from evowiki.sources.parse_pdf import render_pages

PDF = Path(__file__).resolve().parents[1] / "fixtures/sources/paper.pdf"


@pytest.mark.parametrize("bbox", [(0.05, 0.12, 0.47, 0.35), (0.53, 0.12, 0.95, 0.35)])
def test_column_crop_is_the_padded_region_not_the_full_width(bbox):
    png = crop_passage(PDF, 1, bbox)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(png)) as crop, Image.open(io.BytesIO(render_pages(PDF.read_bytes(), [1])[0])) as full:
        assert 400 < crop.width < full.width * 0.6
        assert 200 < crop.height < full.height * 0.4
        assert crop.getextrema() != ((255, 255),) * 3


def test_unreliable_width_uses_whole_width_and_invalid_height_errors():
    png = crop_passage(PDF.read_bytes(), 1, (float("nan"), 0.1, 0.1, 0.3))
    with Image.open(io.BytesIO(png)) as crop:
        assert crop.width > 1000 and crop.height < 500
    with pytest.raises(ValueError, match="原文位置"):
        crop_passage(PDF, 1, (0.1, 0.4, 0.3, 0.2))
    with pytest.raises(ValueError, match="page out of range"):
        crop_passage(PDF, 100, (0, 0.1, 1, 0.3))


def test_intrinsic_rotation_uses_rendered_page_coordinates():
    # Rotate a committed fixture in memory: no new library or generated fixture on disk.
    with pdfium.PdfDocument(PDF) as doc:
        page = doc[0]
        page.set_rotation(90)
        page.close()
        buffer = io.BytesIO()
        doc.save(buffer)
    data = buffer.getvalue()
    with Image.open(io.BytesIO(render_pages(data, [1])[0])) as full:
        assert full.width > full.height
        expected = full.crop((0, 0, full.width, full.height))
        with Image.open(io.BytesIO(crop_passage(data, 1, (0, 0, 1, 1)))) as actual:
            assert actual.size == expected.size
            assert ImageChops.difference(actual, expected).getbbox() is None


def test_two_columns_do_not_include_the_other_passage():
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(600, 800))
    # Two distinguishable paragraphs, on the same horizontal band of a two-column page.
    pdf.setFillColorRGB(1, 0, 0)
    pdf.rect(30, 560, 240, 160, fill=1, stroke=0)
    pdf.setFillColorRGB(0, 0, 1)
    pdf.rect(330, 560, 240, 160, fill=1, stroke=0)
    pdf.setFillColorRGB(0, 0, 0)
    pdf.drawString(40, 680, "Left column: first passage")
    pdf.drawString(340, 680, "Right column: another passage")
    pdf.save()
    data = buffer.getvalue()
    for bbox, expected, absent in [((0.05, 0.1, 0.45, 0.3), (255, 0, 0), (0, 0, 255)),
                                    ((0.55, 0.1, 0.95, 0.3), (0, 0, 255), (255, 0, 0))]:
        with Image.open(io.BytesIO(crop_passage(data, 1, bbox))) as crop:
            colors = {color for _, color in crop.convert("RGB").getcolors(crop.width * crop.height)}
            assert expected in colors and absent not in colors
