"""Prepares uploaded files for vision models that only accept images (e.g. Groq).

- Images: downscaled and re-encoded as JPEG so they stay under API size limits.
- PDFs: text layer extracted with pypdf; pages rendered to images with pypdfium2
  (when installed) so scanned PDFs work too.
"""
from __future__ import annotations

import base64
from io import BytesIO

MAX_SIDE = 2000          # px
MAX_B64_BYTES = 3_500_000


def image_to_jpeg_b64(data: bytes) -> str:
    from PIL import Image, ImageOps

    img = Image.open(BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    # Small or low-res photos: upscale so small print stays legible to the model.
    if max(img.size) < 1200:
        f = 1200 / max(img.size)
        img = img.resize((round(img.width * f), round(img.height * f)), Image.LANCZOS)
    quality = 88
    while True:
        im = img.copy()
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        buf = BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True)
        b64 = base64.standard_b64encode(buf.getvalue()).decode()
        if len(b64) <= MAX_B64_BYTES or quality <= 45:
            return b64
        quality -= 15
        img = im


def pdf_text(data: bytes, max_pages: int = 10) -> str:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    parts = []
    for i, page in enumerate(reader.pages[:max_pages], 1):
        txt = (page.extract_text() or "").strip()
        if txt:
            parts.append(f"--- Page {i} ---\n{txt}")
    return "\n\n".join(parts)


def pdf_page_images(data: bytes, max_pages: int = 3) -> list[str]:
    """Renders the first pages to JPEG base64. Returns [] if pypdfium2 is missing."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return []
    pdf = pdfium.PdfDocument(data)
    out = []
    try:
        for i in range(min(len(pdf), max_pages)):
            pil = pdf[i].render(scale=2).to_pil()
            buf = BytesIO()
            pil.convert("RGB").save(buf, "PNG")
            out.append(image_to_jpeg_b64(buf.getvalue()))
    finally:
        pdf.close()
    return out


def image_strips(data: bytes, n: int = 3, overlap: float = 0.07) -> list[str]:
    """Cuts a page into n horizontal strips that overlap a little, each upscaled for small print."""
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(BytesIO(data)))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    step = h / n
    out = []
    for i in range(n):
        top = max(0, int(i * step - overlap * h))
        bottom = min(h, int((i + 1) * step + overlap * h))
        strip = img.crop((0, top, w, bottom))
        if strip.width < 1600:
            f = 1600 / strip.width
            strip = strip.resize((1600, round(strip.height * f)), Image.LANCZOS)
        buf = BytesIO()
        strip.save(buf, "PNG")
        out.append(image_to_jpeg_b64(buf.getvalue()))
    return out
