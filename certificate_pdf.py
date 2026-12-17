"""Place a processed applicant portrait onto a one-page certificate PDF."""
from pathlib import Path


# Normalized to the page shown in the user's sample: portrait at upper right,
# alongside the recipient name and below the top logos.
PHOTO_RECT = (0.75, 0.18, 0.89, 0.325)


def add_photo_to_certificate(source_pdf: str | Path, photo_file: str | Path, output_pdf: str | Path):
    from io import BytesIO
    import cv2
    import numpy as np
    from PIL import Image, ImageOps
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    from photo_processor import _upright_by_quarter_turns

    source_pdf = Path(source_pdf)
    photo_file = Path(photo_file)
    output_pdf = Path(output_pdf)
    if source_pdf.suffix.lower() != ".pdf" or not source_pdf.is_file():
        raise ValueError("Choose the downloaded TeachLoop certificate PDF.")
    if not photo_file.is_file():
        raise ValueError("The approved, processed applicant photo could not be found.")
    with Image.open(photo_file) as source_image:
        portrait = ImageOps.exif_transpose(source_image).convert("RGB")
    face_detector = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"))
    eye_detector = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_eye.xml"))
    portrait, photo_rotation, _ = _upright_by_quarter_turns(
        portrait, face_detector, cv2, np, eye_detector)
    reader = PdfReader(str(source_pdf), strict=False)
    if not reader.pages:
        raise ValueError("The certificate PDF has no pages.")
    writer = PdfWriter(clone_from=reader)
    page = writer.pages[0]
    bounds = page.mediabox
    page_width, page_height = float(bounds.width), float(bounds.height)
    x0, y0, x1, y1 = PHOTO_RECT
    image_width = page_width * (x1 - x0)
    image_height = page_height * (y1 - y0)
    image_x = float(bounds.left) + page_width * x0
    image_y = float(bounds.bottom) + page_height * (1 - y1)
    overlay_buffer = BytesIO()
    overlay = canvas.Canvas(overlay_buffer, pagesize=(page_width, page_height), pageCompression=1)
    overlay.drawImage(ImageReader(portrait), image_x, image_y,
                      width=image_width, height=image_height,
                      preserveAspectRatio=False, mask="auto")
    overlay.save()
    overlay_buffer.seek(0)
    overlay_page = PdfReader(overlay_buffer, strict=False).pages[0]
    page.merge_page(overlay_page)
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with output_pdf.open("wb") as output_file:
        writer.write(output_file)
    if output_pdf.stat().st_size > 10 * 1024 * 1024:
        output_pdf.unlink(missing_ok=True)
        raise ValueError("The composed certificate exceeds SBY's 10 MB PDF limit.")
    return output_pdf
