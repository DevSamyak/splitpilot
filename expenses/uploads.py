from dataclasses import dataclass
import hashlib
from io import BytesIO
import uuid

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_IMAGE_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}


class InvalidUpload(ValueError):
    """Raised when an uploaded image fails type, size, or Pillow integrity validation."""


@dataclass(frozen=True)
class ValidatedQrUpload:
    content_file: ContentFile
    sha256: str
    upi_uri: str


def _read_bounded_bytes(uploaded_file) -> bytes:
    declared_size = getattr(uploaded_file, "size", None)
    if declared_size is not None and declared_size > MAX_UPLOAD_BYTES:
        raise InvalidUpload("Image must be 5 MB or smaller.")
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    raw_bytes = uploaded_file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise InvalidUpload("Image must be 5 MB or smaller.")
    if not raw_bytes:
        raise InvalidUpload("Uploaded image is empty.")
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    return raw_bytes


def decode_upi_qr(raw_bytes: bytes) -> str:
    """Try decoding a UPI QR code using OpenCV; return '' on any decode/runtime failure."""
    try:
        import cv2
        import numpy as np

        with Image.open(BytesIO(raw_bytes)) as img:
            rgb_img = ImageOps.exif_transpose(img).convert("RGB")
            pixels = np.asarray(rgb_img)

        detector = cv2.QRCodeDetector()
        decoded, _, _ = detector.detectAndDecode(pixels)
    except Exception:
        return ""

    cleaned = (decoded or "").strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or len(cleaned) > 500
        or not cleaned.lower().startswith("upi://")
    ):
        return ""
    return cleaned


def validate_and_inspect_qr(uploaded_file) -> ValidatedQrUpload:
    """Validate an uploaded QR image (PNG/JPEG/WebP, <=5 MB) and inspect optional UPI URI."""
    raw_bytes = _read_bounded_bytes(uploaded_file)
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            image_format = (img.format or "").upper()
            if image_format not in ALLOWED_IMAGE_FORMATS:
                raise InvalidUpload("Upload a PNG, JPEG, or WebP image.")
            img.verify()

        # verify() leaves the handle unusable and only checks headers; load() decodes pixel rows.
        with Image.open(BytesIO(raw_bytes)) as img:
            img.load()
    except InvalidUpload:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Exception) as exc:
        raise InvalidUpload("Upload a valid PNG, JPEG, or WebP image.") from exc

    ext, _ = ALLOWED_IMAGE_FORMATS[image_format]
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    upi_uri = decode_upi_qr(raw_bytes)
    content_file = ContentFile(raw_bytes, name=f"{uuid.uuid4().hex}.{ext}")
    return ValidatedQrUpload(content_file=content_file, sha256=sha256, upi_uri=upi_uri)
