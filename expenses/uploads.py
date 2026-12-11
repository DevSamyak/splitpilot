from dataclasses import dataclass
from io import BytesIO

from django.core.files.base import ContentFile
from PIL import Image, ImageOps

from chat.uploads import (
    ALLOWED_IMAGE_FORMATS,
    InvalidUpload,
    MAX_UPLOAD_BYTES,
    serve_private_image,
    validate_image_upload,
)

__all__ = [
    "ALLOWED_IMAGE_FORMATS",
    "InvalidUpload",
    "MAX_UPLOAD_BYTES",
    "ValidatedProofUpload",
    "ValidatedQrUpload",
    "decode_upi_qr",
    "serve_private_proof_image",
    "validate_and_inspect_qr",
    "validate_proof_upload",
]


@dataclass(frozen=True)
class ValidatedQrUpload:
    content_file: ContentFile
    sha256: str
    upi_uri: str


@dataclass(frozen=True)
class ValidatedProofUpload:
    content_file: ContentFile
    sha256: str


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
    validated = validate_image_upload(uploaded_file)
    upi_uri = decode_upi_qr(validated.raw_bytes)
    return ValidatedQrUpload(
        content_file=validated.content_file,
        sha256=validated.sha256,
        upi_uri=upi_uri,
    )


def validate_proof_upload(uploaded_file) -> ValidatedProofUpload:
    """Validate a payment proof screenshot (PNG/JPEG/WebP, <=5 MB) via Pillow + SHA-256."""
    validated = validate_image_upload(uploaded_file)
    return ValidatedProofUpload(
        content_file=validated.content_file,
        sha256=validated.sha256,
    )


def serve_private_proof_image(proof):
    """Serve a payment proof image through Django's configured private storage backend."""
    return serve_private_image(proof.image, "No screenshot image available for this proof.")
