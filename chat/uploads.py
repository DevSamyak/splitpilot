from dataclasses import dataclass
import hashlib
from io import BytesIO
import uuid

from django.core.files.base import ContentFile
from django.http import Http404, HttpResponse
from PIL import Image, UnidentifiedImageError

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_IMAGE_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}
IMAGE_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class InvalidUpload(ValueError):
    """Raised when an uploaded image fails type, size, or Pillow integrity validation."""


@dataclass(frozen=True)
class ValidatedImageUpload:
    content_file: ContentFile
    raw_bytes: bytes
    sha256: str
    extension: str
    content_type: str


def read_bounded_bytes(uploaded_file) -> bytes:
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


def validate_image_upload(uploaded_file) -> ValidatedImageUpload:
    """Validate an uploaded image (PNG/JPEG/WebP, <= 5 MB) with Pillow and return sanitized bytes."""
    raw_bytes = read_bounded_bytes(uploaded_file)
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            image_format = (img.format or "").upper()
            if image_format not in ALLOWED_IMAGE_FORMATS:
                raise InvalidUpload("Upload a PNG, JPEG, or WebP image.")
            img.verify()

        # verify() leaves the handle unusable and only checks headers; load() decodes pixels.
        with Image.open(BytesIO(raw_bytes)) as img:
            img.load()
    except InvalidUpload:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Exception) as exc:
        raise InvalidUpload("Upload a valid PNG, JPEG, or WebP image.") from exc

    ext, mime = ALLOWED_IMAGE_FORMATS[image_format]
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    content_file = ContentFile(raw_bytes, name=f"{uuid.uuid4().hex}.{ext}")
    return ValidatedImageUpload(
        content_file=content_file,
        raw_bytes=raw_bytes,
        sha256=sha256,
        extension=ext,
        content_type=mime,
    )


def serve_private_image(image_field, missing_message: str = "Image is unavailable.") -> HttpResponse:
    """Read and serve an authorised image field with strict private no-store headers."""
    if not image_field:
        raise Http404(missing_message)

    filename = image_field.name.lower()
    content_type = "application/octet-stream"
    for suffix, mime in IMAGE_CONTENT_TYPES.items():
        if filename.endswith(suffix):
            content_type = mime
            break

    try:
        with image_field.open("rb") as file_handle:
            data = file_handle.read()
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise Http404(missing_message) from exc

    response = HttpResponse(data, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
