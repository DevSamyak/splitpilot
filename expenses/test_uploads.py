from datetime import timedelta
import hashlib
from io import BytesIO
import sys
import types

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image
import pytest

from accounts.models import User
from chat.services import create_group, join_group, update_upi_id
from expenses import clock
from expenses.services import create_expense
from expenses.uploads import InvalidUpload, MAX_UPLOAD_BYTES, validate_and_inspect_qr

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolated_media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def group_pair():
    aman_u = User.objects.create_user(username="u1", first_name="Aman")
    kabir_u = User.objects.create_user(username="u2", first_name="Kabir")
    out_u = User.objects.create_user(username="u3", first_name="Out")
    group_a = create_group(user=aman_u, name="Group A", display_name="Aman", payment_mode="demo")
    aman = group_a.memberships.get(user=aman_u)
    kabir = join_group(user=kabir_u, token=group_a.invite_token, display_name="Kabir")
    group_b = create_group(user=out_u, name="Group B", display_name="Out", payment_mode="real")
    return group_a, aman, kabir, group_b, out_u, kabir_u, aman_u


def _make_image_bytes(fmt: str) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color=(20, 120, 110)).save(buf, format=fmt)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("fmt", "filename", "mime"),
    [
        ("PNG", "qr.png", "image/png"),
        ("JPEG", "qr.jpg", "image/jpeg"),
        ("WEBP", "qr.webp", "image/webp"),
    ],
)
def test_qr_upload_accepts_allowed_formats_and_serves_authorised_only(
    client, group_pair, fmt, filename, mime
):
    group_a, aman, kabir, group_b, out_u, kabir_u, aman_u = group_pair
    raw = _make_image_bytes(fmt)
    upload = SimpleUploadedFile(filename, raw, content_type=mime)

    expense = create_expense(
        group=group_a,
        payer=aman,
        title="QR Test",
        total_paise=20_000,
        due_at=clock.now(group_a) + timedelta(hours=2),
        participant_ids=[kabir.pk],
        split_mode="equal",
        qr_file=upload,
    )
    assert expense.qr_sha256 == hashlib.sha256(raw).hexdigest()
    assert expense.qr_image

    qr_url = reverse("expenses:expense_qr", args=[group_a.pk, expense.pk])
    assert client.get(qr_url, secure=True).url == f"/login/?next={qr_url}"

    # Group outsider gets 404 even when signed in.
    client.force_login(out_u)
    assert client.get(qr_url, secure=True).status_code == 404
    assert client.get(
        reverse("expenses:expense_qr", args=[group_b.pk, expense.pk]), secure=True
    ).status_code == 404

    # Both payer and debtor in the same group receive exact bytes with private cache headers.
    for user in (aman_u, kabir_u):
        client.force_login(user)
        resp = client.get(qr_url, secure=True)
        assert resp.status_code == 200
        assert resp["Content-Type"] == mime
        assert resp["Cache-Control"] == "private, no-store"
        assert resp["X-Content-Type-Options"] == "nosniff"
        assert resp.content == raw


def test_qr_upload_rejects_bad_types_corrupt_empty_and_oversized():
    with pytest.raises(InvalidUpload, match="empty"):
        validate_and_inspect_qr(SimpleUploadedFile("empty.png", b"", content_type="image/png"))

    with pytest.raises(InvalidUpload, match="valid PNG, JPEG, or WebP"):
        validate_and_inspect_qr(SimpleUploadedFile("fake.png", b"not-actually-an-image", content_type="image/png"))

    # Truncated PNG header triggers Pillow verification error.
    valid_png = _make_image_bytes("PNG")
    with pytest.raises(InvalidUpload):
        validate_and_inspect_qr(SimpleUploadedFile("trunc.png", valid_png[:24], content_type="image/png"))

    bmp_bytes = _make_image_bytes("BMP")
    with pytest.raises(InvalidUpload, match="PNG, JPEG, or WebP"):
        validate_and_inspect_qr(SimpleUploadedFile("bad.bmp", bmp_bytes, content_type="image/bmp"))

    oversized = SimpleUploadedFile(
        "huge.png", b"x" * (MAX_UPLOAD_BYTES + 1), content_type="image/png"
    )
    with pytest.raises(InvalidUpload, match="5 MB"):
        validate_and_inspect_qr(oversized)


def test_qr_decode_extracts_upi_uri_or_falls_back_gracefully(group_pair, monkeypatch):
    group_a, aman, kabir, *_ = group_pair
    update_upi_id(member=aman, upi_id="fallback@upi")
    raw = _make_image_bytes("PNG")

    class _FakeDetector:
        def __init__(self, payload: str, fail: bool = False):
            self.payload = payload
            self.fail = fail

        def detectAndDecode(self, _pixels):
            if self.fail:
                raise RuntimeError("decoder error")
            return self.payload, None, None

    # Inject a lightweight fake cv2/numpy module to test both decoded upi:// and non-upi fallback deterministically.
    fake_numpy = types.SimpleNamespace(asarray=lambda img: img)

    monkeypatch.setitem(sys.modules, "numpy", fake_numpy)
    monkeypatch.setitem(
        sys.modules,
        "cv2",
        types.SimpleNamespace(QRCodeDetector=lambda: _FakeDetector("upi://pay?pa=qr@icici&pn=Aman")),
    )
    decoded_exp = create_expense(
        group=group_a, payer=aman, title="Decoded", total_paise=10_000,
        due_at=clock.now(group_a) + timedelta(days=1), participant_ids=[kabir.pk],
        split_mode="equal", qr_file=SimpleUploadedFile("qr1.png", raw, content_type="image/png"),
    )
    assert decoded_exp.upi_uri == "upi://pay?pa=qr@icici&pn=Aman"

    # Non-UPI QR string and broken decoder both store image and fall back to payer's upi_id.
    for fake_detector in (_FakeDetector("https://not-upi.example"), _FakeDetector("", fail=True)):
        monkeypatch.setitem(
            sys.modules,
            "cv2",
            types.SimpleNamespace(QRCodeDetector=lambda d=fake_detector: d),
        )
        fallback_exp = create_expense(
            group=group_a, payer=aman, title="Fallback", total_paise=10_000,
            due_at=clock.now(group_a) + timedelta(days=1), participant_ids=[kabir.pk],
            split_mode="equal", qr_file=SimpleUploadedFile("qr2.png", raw, content_type="image/png"),
        )
        assert fallback_exp.qr_image
        assert fallback_exp.upi_uri == "upi://pay?pa=fallback@upi&pn=Aman"
