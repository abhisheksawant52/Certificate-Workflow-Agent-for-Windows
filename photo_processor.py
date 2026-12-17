"""Prepare certificate photos locally while preserving source names (for example row_12)."""
from __future__ import annotations

import csv
import io
import random
from pathlib import Path


TARGET_SIZE = (207, 266)
MIN_REVIEW_BYTES = 15 * 1024
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def _detect_face(image, detector, cv2, np):
    rgb = np.asarray(image.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(32, 32))
    if len(faces) == 0:
        return None
    return max((tuple(map(int, f)) for f in faces), key=lambda f: f[2] * f[3])


def _upright_by_quarter_turns(image, detector, cv2, np, eye_detector=None):
    if eye_detector is None:
        eye_path = Path(cv2.data.haarcascades) / "haarcascade_eye.xml"
        eye_detector = cv2.CascadeClassifier(str(eye_path))
    best = None
    for degrees in (0, 90, 180, 270):
        candidate = image.rotate(degrees, expand=True) if degrees else image.copy()
        width, height = candidate.size
        gray = cv2.cvtColor(np.asarray(candidate.convert("RGB")), cv2.COLOR_RGB2GRAY)
        face = _detect_face(candidate, detector, cv2, np)
        eye_pair, eye_upright = 0, 0.0
        if not eye_detector.empty():
            all_eyes = eye_detector.detectMultiScale(gray, scaleFactor=1.05, minNeighbors=5, minSize=(10, 10))
            pair_scores = []
            for i, a in enumerate(all_eyes):
                ax, ay, aw, ah = map(int, a)
                for b in all_eyes[i + 1:]:
                    bx, by, bw, bh = map(int, b)
                    acx, bcx = ax + aw / 2, bx + bw / 2
                    acy, bcy = ay + ah / 2, by + bh / 2
                    if (abs(acy - bcy) <= height * 0.045
                            and width * 0.10 <= abs(acx - bcx) <= width * 0.55
                            and width * 0.18 <= (acx + bcx) / 2 <= width * 0.82):
                        eye_ratio = ((acy + bcy) / 2) / max(1, height)
                        # Eyes usually sit around the upper third of a portrait.
                        # Score each pair separately so false detections elsewhere
                        # cannot average a clearly inverted face into an upright one.
                        upright_score = max(0.0, 1.0 - abs(eye_ratio - 0.36) / 0.36)
                        pair_scores.append(upright_score)
            if pair_scores:
                eye_pair = 1
                eye_upright = max(pair_scores)
        if face:
            x, y, fw, fh = face
            face_gray = gray[y:y + fh, x:x + fw]
            face_center_y = (y + fh / 2) / max(1, height)
            face_position = max(0.0, 1.0 - abs(face_center_y - 0.40) / 0.45)
            face_area = fw * fh
        else:
            eye_pair, eye_upright, face_position, face_area = 0, 0.0, 0.0, 0
        portrait = int(height >= width)
        score = (eye_pair, eye_upright, face_position, portrait, face_area)
        if best is None or score > best[0]:
            best = (score, candidate, degrees, face)
    return best[1], best[2], best[3]


def _crop_box(size, face):
    width, height = size
    aspect = TARGET_SIZE[0] / TARGET_SIZE[1]
    if width / height > aspect:
        crop_w, crop_h = round(height * aspect), height
    else:
        crop_w, crop_h = width, round(width / aspect)
    if face:
        x, y, fw, fh = face
        center_x = x + fw / 2
        center_y = y + fh / 2 - crop_h * 0.02
        left = round(center_x - crop_w / 2)
        top = round(center_y - crop_h * 0.36)
    else:
        left = (width - crop_w) // 2
        top = (height - crop_h) // 2
    left = min(max(0, left), width - crop_w)
    top = min(max(0, top), height - crop_h)
    return left, top, left + crop_w, top + crop_h


def process_folder(source_folder: str | Path, progress=None):
    """Remove backgrounds, rotate in 90-degree steps, crop, resize, and report.

    Outputs keep each input file's stem in a separate `_processed` folder. The
    function returns paths for a report and a contact sheet of up to 20 random
    outputs so a person can review face clipping before using them.
    """
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    from rembg import new_session, remove

    source = Path(source_folder)
    output = source / "_processed"
    output.mkdir(exist_ok=True)
    files = sorted((p for p in source.rglob("*") if p.is_file() and output not in p.parents and p.suffix.lower() in IMAGE_EXTENSIONS),
                   key=lambda p: p.name.casefold())
    if not files:
        raise ValueError("No supported image files were found directly in that folder.")

    detector_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
    detector = cv2.CascadeClassifier(str(detector_path))
    if detector.empty():
        raise RuntimeError("OpenCV's built-in face detector could not be loaded.")
    eye_detector = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_eye.xml"))
    if progress:
        progress(0, 0, "Loading the AI background-removal model. First run may take a few minutes…")
    session = new_session("u2net")
    report, outputs, seen = [], [], set()
    total = len(files)
    if progress:
        progress(0, 0, "AI model loaded. Preparing the applicant photo…")
    for index, path in enumerate(files, start=1):
        item = {"filename": path.name, "rotation_degrees": 0, "face_found": False,
                "size_bytes": "", "under_15kb": "", "status": "", "notes": ""}
        relative = path.relative_to(source)
        unique_name = (str(relative.parent).casefold(), path.stem.casefold())
        if unique_name in seen:
            item["status"] = "Skipped duplicate filename stem"
            report.append(item)
            continue
        seen.add(unique_name)
        if progress:
            progress(0, 0, f"Removing the background and preparing photo {index} of {total}…")
        try:
            with Image.open(path) as opened:
                original = ImageOps.exif_transpose(opened).convert("RGB")
            upright, degrees, face = _upright_by_quarter_turns(original, detector, cv2, np, eye_detector)
            item["rotation_degrees"] = degrees
            item["face_found"] = bool(face)
            source_bytes = io.BytesIO()
            upright.save(source_bytes, format="PNG")
            cutout_bytes = remove(source_bytes.getvalue(), session=session)
            cutout = Image.open(io.BytesIO(cutout_bytes)).convert("RGBA")
            cutout = cutout.crop(_crop_box(cutout.size, face))
            cutout = cutout.resize(TARGET_SIZE, Image.Resampling.LANCZOS)
            white = Image.new("RGBA", TARGET_SIZE, (255, 255, 255, 255))
            white.alpha_composite(cutout)
            destination = output / relative.parent / f"{path.stem}.jpg"
            destination.parent.mkdir(parents=True, exist_ok=True)
            white.convert("RGB").save(destination, format="JPEG", quality=88, optimize=True)
            size = destination.stat().st_size
            item["size_bytes"] = size
            item["under_15kb"] = size < MIN_REVIEW_BYTES
            item["status"] = "OK"
            notes = []
            if not face:
                notes.append("No face found; center-cropped")
            if size < MIN_REVIEW_BYTES:
                notes.append("Under 15 KB; review image/detail")
            notes.append("Spot-check hair and shoulders for clipping")
            item["notes"] = "; ".join(notes)
            outputs.append(destination)
        except Exception as e:
            item["status"] = "Error"
            item["notes"] = str(e)[:300]
        report.append(item)
        if progress:
            progress(index, total, path.name)

    report_path = output / "photo_processing_report.csv"
    with report_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(report[0].keys()))
        writer.writeheader()
        writer.writerows(report)

    contact_path = output / "spot_check_contact_sheet.jpg"
    sample = random.Random().sample(outputs, min(20, len(outputs))) if outputs else []
    if sample:
        columns, cell_w, image_h, label_h = 4, 207, 266, 30
        rows = (len(sample) + columns - 1) // columns
        sheet = Image.new("RGB", (columns * cell_w, rows * (image_h + label_h)), "white")
        draw = ImageDraw.Draw(sheet)
        for i, image_path in enumerate(sample):
            with Image.open(image_path) as im:
                thumb = im.convert("RGB")
            x, y = (i % columns) * cell_w, (i // columns) * (image_h + label_h)
            sheet.paste(thumb, (x, y))
            draw.text((x + 3, y + image_h + 5), image_path.name, fill="black", font=ImageFont.load_default())
        sheet.save(contact_path, format="JPEG", quality=92, optimize=True)
    return {"output_folder": str(output), "report": str(report_path),
            "contact_sheet": str(contact_path) if sample else "", "total": total,
            "processed": len(outputs), "errors": sum(r["status"] != "OK" for r in report),
            "no_face": sum(r["face_found"] is False and r["status"] == "OK" for r in report),
            "under_15kb": sum(r["under_15kb"] is True for r in report)}
