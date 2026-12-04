"""Inline email images are shrunk and capped so reports stay under SMTP limits."""
from io import BytesIO

import pytest
from PIL import Image

from src.utils import email_sender as es


def _jpeg_bytes(size_px: int, noise: bool = True) -> bytes:
    import os

    if noise:
        img = Image.frombytes('RGB', (size_px, size_px), os.urandom(size_px * size_px * 3))
    else:
        img = Image.new('RGB', (size_px, size_px), (10, 120, 60))
    out = BytesIO()
    img.save(out, format='JPEG', quality=95)
    return out.getvalue()


class _Resp:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.content = content
        self.headers = {'Content-Type': 'image/jpeg'}


def _html(n: int) -> str:
    return ''.join(f'<img src="https://img.example.com/p{i}.jpg">' for i in range(n))


def test_large_image_is_downscaled(monkeypatch):
    big = _jpeg_bytes(1600)
    assert len(big) > es.INLINE_IMAGE_MAX_BYTES
    monkeypatch.setattr(es.requests, 'get', lambda *a, **k: _Resp(big))

    html, parts = es._inline_remote_images(_html(1))

    assert len(parts) == 1
    payload = parts[0].get_payload(decode=True)
    assert len(payload) <= es.INLINE_IMAGE_MAX_BYTES
    with Image.open(BytesIO(payload)) as img:
        assert max(img.size) <= es.INLINE_IMAGE_MAX_PX
    assert 'cid:inline-image-1' in html


def test_small_image_passes_through_unchanged(monkeypatch):
    small = _jpeg_bytes(100, noise=False)
    assert len(small) <= es.INLINE_IMAGE_MAX_BYTES
    monkeypatch.setattr(es.requests, 'get', lambda *a, **k: _Resp(small))

    _, parts = es._inline_remote_images(_html(1))

    assert parts[0].get_payload(decode=True) == small


def test_unshrinkable_image_keeps_remote_url(monkeypatch):
    junk = b'\xff' * (es.INLINE_IMAGE_MAX_BYTES + 1)
    monkeypatch.setattr(es.requests, 'get', lambda *a, **k: _Resp(junk))

    html, parts = es._inline_remote_images(_html(1))

    assert parts == []
    assert 'https://img.example.com/p0.jpg' in html


def test_total_inline_budget_is_capped(monkeypatch):
    small = _jpeg_bytes(100, noise=False)
    monkeypatch.setattr(es.requests, 'get', lambda *a, **k: _Resp(small))
    monkeypatch.setattr(es, 'INLINE_IMAGES_TOTAL_MAX_BYTES', len(small) * 3)

    html, parts = es._inline_remote_images(_html(10))

    assert len(parts) == 3
    assert 'https://img.example.com/p3.jpg' in html


@pytest.mark.parametrize('n_images', [24])
def test_report_with_many_large_images_stays_small(monkeypatch, n_images):
    big = _jpeg_bytes(1600)
    monkeypatch.setattr(es.requests, 'get', lambda *a, **k: _Resp(big))

    msg = es._build_mime_message('a@163.com', 'a@163.com', 's', _html(n_images), None)

    assert len(msg.as_bytes()) < 5 * 1024 * 1024
