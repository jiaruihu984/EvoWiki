"""Images for the model: shrink to what Claude reads well, keep the original's sha for identity."""

import base64
import hashlib
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

from evowiki.llm.chat import ImageMedia, ImagePart
from evowiki.sources.parsed import ParseError

MAX_EDGE = 1568
MAX_BYTES = 4_500_000
MSG_BAD_IMAGE = "无法打开该图片"

_FORMATS: dict[str, tuple[str, ImageMedia]] = {
    "PNG": ("PNG", "image/png"), "JPEG": ("JPEG", "image/jpeg"), "WEBP": ("WEBP", "image/webp"),
}


def _encode(img: Image.Image, fmt: str) -> bytes:
    buf = BytesIO()
    if fmt == "JPEG":
        img.convert("RGB").save(buf, "JPEG", quality=85)
    else:
        img.save(buf, fmt)
    return buf.getvalue()


def check_image(data: bytes) -> None:
    if not (data.startswith((b"\x89PNG", b"\xff\xd8\xff")) or
            (len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP")):
        raise ParseError(MSG_BAD_IMAGE)
    try:
        with Image.open(BytesIO(data)) as im:
            im.verify()
            # Pillow stops at IEND before checking its four CRC bytes.
            if im.format == "PNG" and not data.endswith(bytes.fromhex("00000000 49454e44 ae426082")):
                raise ParseError(MSG_BAD_IMAGE)
        with Image.open(BytesIO(data)) as img:
            img.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ParseError(MSG_BAD_IMAGE) from exc


def prepare_image(data: bytes) -> tuple[ImageMedia, bytes]:
    """Long edge above MAX_EDGE is scaled down in proportion; PNG/JPEG/WebP keep their format
    (anything else becomes PNG); a result over MAX_BYTES is saved as JPEG q=85 instead."""
    try:
        img = Image.open(BytesIO(data))
        img.load()
        original = img.format
        orientation = img.getexif().get(274, 1)
        img = ImageOps.exif_transpose(img)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ParseError(MSG_BAD_IMAGE) from exc
    fmt, media = _FORMATS.get(original or "", ("PNG", "image/png"))
    resized = max(img.size) > MAX_EDGE
    if resized:
        scale = MAX_EDGE / max(img.size)
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                         Image.LANCZOS)
    elif orientation == 1 and original in _FORMATS and len(data) <= MAX_BYTES:
        return media, data   # already fine: send the bytes untouched
    try:
        out = _encode(img, fmt)
        if len(out) > MAX_BYTES:
            fmt, media = "JPEG", "image/jpeg"
            out = _encode(img, fmt)
    except (OSError, ValueError) as exc:
        raise ParseError(MSG_BAD_IMAGE) from exc
    return media, out


def image_part(data: bytes, name: str) -> ImagePart:
    media, out = prepare_image(data)
    return ImagePart(media_type=media, sha256=hashlib.sha256(data).hexdigest(),
                     data_b64=base64.b64encode(out).decode("ascii"), name=name)
