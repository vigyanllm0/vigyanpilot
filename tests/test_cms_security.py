"""Second-pass audit regressions for the CMS backend (FastAPI).

Covers:
  - main-app user tokens must NOT be exchanged for CMS staff access
  - CMS media upload sanitizes SVG and validates video magic bytes/extensions
  - public page-view telemetry stores a hashed IP, not the raw address
  - production deploy config sets explicit CORS origins
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys

import pytest

os.environ.setdefault("JWT_SECRET", "cms-security-unit-test-secret-0123456789abcdef")
os.environ.pop("S3_BUCKET", None)

_BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
sys.path.insert(0, _BACKEND)

# backend/config.py parses DATABASE_URL at import time; the full-suite env
# intentionally uses DATABASE_URL="" for SQLite mode, which SQLAlchemy cannot
# parse. Provide a valid SQLite URL just for this backend import, then
# restore the caller's environment untouched.
_prev_db_url = os.environ.get("DATABASE_URL")
os.environ["DATABASE_URL"] = "sqlite:////tmp/vl_cms_security_unused.db"
try:
    import deps as cms_deps  # noqa: E402
    import routes.auth as cms_auth  # noqa: E402
    import routes.media as cms_media  # noqa: E402
    import routes.public as cms_public  # noqa: E402
finally:
    if _prev_db_url is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _prev_db_url
from fastapi import HTTPException  # noqa: E402
from models import AdminUser  # noqa: E402


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._payload).encode()


def _fake_urlopen(payload):
    return lambda *a, **k: _Resp(payload)


class _RaiseDB:
    """DB stand-in that must never be touched for rejected tokens."""

    def query(self, *a, **k):
        raise AssertionError("DB must not be queried for a rejected web token")


class _FakeQuery:
    def __init__(self, existing):
        self._existing = existing

    def filter(self, *a, **k):
        return self

    def first(self):
        return self._existing


class _FakeDB:
    def __init__(self, existing=None):
        self.existing = existing
        self.added = []
        self.commits = 0

    def query(self, *a, **k):
        return _FakeQuery(self.existing)

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for o in self.added:
            if getattr(o, "id", None) is None:
                o.id = "cms-new-1"

    def commit(self):
        self.commits += 1


def test_cms_exchange_rejects_normal_user_token(monkeypatch):
    monkeypatch.setattr(cms_auth.urllib.request, "urlopen", _fake_urlopen({
        "user": {"email": "normal@example.com", "role": "user", "name": "Normal"},
        "is_admin": False,
    }))
    with pytest.raises(HTTPException) as exc:
        cms_auth._exchange_token("web-token", db=_RaiseDB())
    assert exc.value.status_code == 403


def test_cms_validate_pf_token_rejects_normal_user(monkeypatch):
    monkeypatch.setattr(cms_deps.urllib.request, "urlopen", _fake_urlopen({
        "user": {"email": "normal@example.com", "role": "user"},
    }))
    assert cms_deps._validate_pf_token("web-token", _RaiseDB()) is None


def test_cms_validate_pf_token_rejects_non_dict_payload(monkeypatch):
    monkeypatch.setattr(cms_deps.urllib.request, "urlopen", _fake_urlopen(["not", "a", "dict"]))
    assert cms_deps._validate_pf_token("web-token", _RaiseDB()) is None


def test_cms_exchange_allows_main_admin_and_provisions_admin(monkeypatch):
    monkeypatch.setattr(cms_auth.urllib.request, "urlopen", _fake_urlopen({
        "user": {"email": "boss@example.com", "role": "admin"},
    }))
    db = _FakeDB(existing=None)
    resp = cms_auth._exchange_token("web-token", db)
    assert resp.user.email == "boss@example.com"
    assert resp.user.role == "admin"
    assert db.added and db.added[0].role == "admin"


def test_cms_validate_pf_token_allows_main_admin(monkeypatch):
    monkeypatch.setattr(cms_deps.urllib.request, "urlopen", _fake_urlopen({
        "role": "admin", "email": "boss@example.com", "display_name": "Boss",
    }))
    db = _FakeDB(existing=None)
    user = cms_deps._validate_pf_token("web-token", db)
    assert isinstance(user, AdminUser)
    assert user.role == "admin" and user.email == "boss@example.com"


class _UploadFile:
    def __init__(self, filename, content_type, data):
        self.filename = filename
        self.content_type = content_type
        self._data = data

    async def read(self):
        return self._data


class _UploadDB:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass

    def refresh(self, obj):
        pass


class _UploadUser:
    id = "u1"
    email = "admin@example.com"


def _run_upload(monkeypatch, filename, content_type, data, alt_text=None, caption=None):
    stored = {}

    def fake_store(year, month, name, raw, mime):
        stored.update({"filename": name, "data": raw, "mime": mime})
        return "/uploads/cms/test/" + name

    monkeypatch.setattr(cms_media, "store", fake_store)
    monkeypatch.setattr(cms_media, "_media_to_item", lambda m: {
        "filename": m.filename, "mime_type": m.mime_type, "size_bytes": m.size_bytes,
    })
    monkeypatch.setattr(cms_media, "MediaUploadResponse",
                        lambda success, data: {"success": success, "data": data})
    db = _UploadDB()
    result = asyncio.run(cms_media.upload_media(
        file=_UploadFile(filename, content_type, data),
        alt_text=alt_text, caption=caption, db=db, user=_UploadUser(),
    ))
    return result, stored, db


def test_cms_media_svg_is_sanitized(monkeypatch):
    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
           b'<script>alert(1)</script><rect onclick="x()" width="5" height="5"/></svg>')
    result, stored, _db = _run_upload(monkeypatch, "evil.svg", "image/svg+xml", svg)
    assert result["success"] is True
    assert stored["filename"].endswith(".svg")
    assert stored["mime"] == "image/svg+xml"
    low = stored["data"].lower()
    assert b"<script" not in low
    assert b"onclick" not in low
    assert b"rect" in low


def test_cms_media_video_magic_validation(monkeypatch):
    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32
    result, stored, _db = _run_upload(monkeypatch, "clip.mp4", "video/mp4", mp4)
    assert result["success"] is True
    assert stored["mime"] == "video/mp4"
    assert stored["filename"].endswith(".mp4")

    # Fake content with a video Content-Type must be rejected (no trusting header)
    with pytest.raises(HTTPException) as exc:
        _run_upload(monkeypatch, "fake.mp4", "video/mp4", b"<svg>not a video</svg>")
    assert exc.value.status_code == 415

    # Disallowed extension is rejected even with valid magic bytes
    with pytest.raises(HTTPException) as exc:
        _run_upload(monkeypatch, "clip.exe", "video/mp4", mp4)
    assert exc.value.status_code == 400


def test_cms_page_view_hashes_ip(monkeypatch):
    class _Page:
        id = "page-1"

    class _Q:
        def filter(self, *a, **k):
            return self

        def first(self):
            return _Page()

    class _DB:
        def __init__(self):
            self.added = []

        def query(self, *a, **k):
            return _Q()

        def add(self, obj):
            self.added.append(obj)

        def commit(self):
            pass

    class _Client:
        host = "203.0.113.9"

    class _Req:
        def __init__(self):
            self.client = _Client()
            self.headers = {"user-agent": "pytest-agent"}

    db = _DB()
    res = cms_public.track_page_view("my-slug", _Req(), db)
    assert res == {"ok": True}
    view = db.added[0]
    from config import JWT_SECRET
    assert view.ip_address != "203.0.113.9"
    assert view.ip_address == hmac.new(
        JWT_SECRET.encode(), b"203.0.113.9", hashlib.sha256
    ).hexdigest()[:32]
    assert view.user_agent == "pytest-agent"


def test_deploy_config_sets_explicit_cors_origins_and_no_null_origin():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, ".github", "workflows", "deploy.yml"), encoding="utf-8") as f:
        deploy = f.read()
    assert "CORS_ORIGINS=https://vigyanllm.in,https://www.vigyanllm.in" in deploy
    with open(os.path.join(root, "primerforge", "security.py"), encoding="utf-8") as f:
        sec = f.read()
    assert '"null"' not in sec
    with open(os.path.join(root, "backend", "config.py"), encoding="utf-8") as f:
        cfg = f.read()
    assert "13.207.60.92" not in cfg
