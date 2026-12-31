import datetime
import logging
import os
import struct
import uuid

from database import get_db
from deps import get_current_user
from .upload import _sanitize_svg
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from models import AdminUser, CMSMedia
from pydantic import BaseModel
from schemas import AuthorInfo, MediaItem, MediaListResponse, MediaUploadResponse
from sqlalchemy.orm import Session
from storage import StorageError, remove, store

logger = logging.getLogger("vigyanllm.cms.media")

router = APIRouter(prefix="/api/v1/cms", tags=["cms-media"])

ALLOWED_IMAGE_MIMES = {
    "image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml",
}
ALLOWED_VIDEO_MIMES = {
    "video/mp4", "video/webm", "video/quicktime",
}
_CANONICAL_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
    "image/gif": ".gif", "image/svg+xml": ".svg",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
}


def _detect_video_mime(data: bytes, declared: str = "") -> str | None:
    """Magic-byte validation for video uploads (never trust Content-Type alone)."""
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    if data[:4] == b"\x1aE\xdf\xa3":
        return "video/webm"
    return None


MAX_IMAGE_SIZE = 5 * 1024 * 1024
MAX_VIDEO_SIZE = 20 * 1024 * 1024


class MediaUpdate(BaseModel):
    alt_text: str | None = None
    caption: str | None = None


def _check_image_magic_bytes(data: bytes) -> str | None:
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return "image/png"
    if data[:2] in (b'\xff\xd8',):
        return "image/jpeg"
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return "image/webp"
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return "image/gif"
    stripped = data[:256].lstrip()
    if stripped.startswith(b'<svg') or stripped.startswith(b'<?xml') or b'<svg' in data[:512]:
        return "image/svg+xml"
    return None


def _get_dimensions(data: bytes, mime: str) -> tuple[int, int]:
    if mime == "image/svg+xml":
        return 0, 0
    try:
        import io

        from PIL import Image as PilImage
        with PilImage.open(io.BytesIO(data)) as img:
            return img.size
    except Exception:
        pass
    try:
        if mime == "image/png":
            w = struct.unpack('>I', data[16:20])[0]
            h = struct.unpack('>I', data[20:24])[0]
            return w, h
        if mime == "image/jpeg":
            i = 0
            while i < len(data) - 1:
                if data[i] == 0xff and data[i + 1] == 0xc0:
                    h = struct.unpack('>H', data[i + 5:i + 7])[0]
                    w = struct.unpack('>H', data[i + 7:i + 9])[0]
                    return w, h
                i += 1
    except struct.error as exc:
        logger.debug("Could not extract image dimensions: %s", exc)
    return 0, 0


def _media_to_item(media: CMSMedia) -> MediaItem:
    uploader_info = None
    if media.uploader:
        uploader_info = AuthorInfo(display_name=media.uploader.display_name, email=media.uploader.email)
    return MediaItem(
        id=media.id,
        filename=media.filename,
        original_name=media.original_name,
        url=media.url,
        mime_type=media.mime_type,
        media_type=media.media_type,
        size_bytes=media.size_bytes,
        width=media.width,
        height=media.height,
        alt_text=media.alt_text,
        caption=media.caption,
        uploaded_by=uploader_info,
        created_at=media.created_at,
    )


@router.post("/upload", response_model=MediaUploadResponse, status_code=201)
async def upload_media(
    file: UploadFile = File(...),
    alt_text: str = Form(None),
    caption: str = Form(None),
    db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    content_type = (file.content_type or "").split(";")[0].strip().lower()
    is_video = content_type in ALLOWED_VIDEO_MIMES

    data = await file.read()

    if is_video:
        if len(data) > MAX_VIDEO_SIZE:
            raise HTTPException(status_code=413, detail="Video exceeds 20 MB limit")
        detected = _detect_video_mime(data, content_type)
        if not detected or detected not in ALLOWED_VIDEO_MIMES:
            raise HTTPException(status_code=415, detail="Video content does not match an allowed video format.")
        if content_type and detected != content_type:
            raise HTTPException(status_code=415, detail="Video content-type does not match the uploaded file.")
        mime = detected
        media_type = "video"
        w, h = 0, 0
    else:
        if len(data) > MAX_IMAGE_SIZE:
            raise HTTPException(status_code=413, detail="File exceeds 5 MB limit")
        magic_mime = _check_image_magic_bytes(data)
        if not magic_mime:
            raise HTTPException(
                status_code=415,
                detail="Cannot determine file type from file content. Allowed: PNG, JPEG, WEBP, GIF, SVG",
            )
        if magic_mime not in ALLOWED_IMAGE_MIMES:
            raise HTTPException(status_code=415, detail=f"MIME type '{magic_mime}' not allowed")
        mime = magic_mime
        media_type = "image"
        w, h = _get_dimensions(data, mime)
        if max(w, h) > 4096:
            raise HTTPException(status_code=400, detail="Image dimensions exceed 4096 px maximum")
        if mime == "image/svg+xml":
            # SECURITY: sanitize SVG (strip scripts/on*/foreignObject/external use)
            data = _sanitize_svg(data)

    now = datetime.datetime.now()
    year = str(now.year)
    month = f"{now.month:02d}"

    orig_ext = os.path.splitext(file.filename)[1].lower()
    if mime.startswith("image/") and orig_ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}:
        raise HTTPException(status_code=400, detail="Image extension not allowed")
    if mime.startswith("video/") and orig_ext not in {".mp4", ".webm", ".mov"}:
        raise HTTPException(status_code=400, detail="Video extension not allowed")
    stem = os.path.splitext(file.filename)[0]
    safe_stem = "".join(c for c in stem if c.isalnum() or c in "-_")[:80]
    random_prefix = uuid.uuid4().hex[:8]
    ext = _CANONICAL_EXT.get(mime, orig_ext)
    new_filename = f"{random_prefix}-{safe_stem or 'media'}{ext}"

    try:
        url = store(year, month, new_filename, data, mime)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=f"Media storage unavailable: {exc}") from exc

    record = CMSMedia(
        filename=new_filename,
        original_name=file.filename,
        url=url,
        mime_type=mime,
        media_type=media_type,
        size_bytes=len(data),
        width=w,
        height=h,
        alt_text=alt_text,
        caption=caption,
        uploaded_by=user.id,
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    logger.info(
        "Uploaded %s (%s, %d bytes) by user %s",
        new_filename, mime, len(data), user.email,
    )

    return MediaUploadResponse(success=True, data=_media_to_item(record))


@router.get("/media", response_model=MediaListResponse)
def list_media(
    media_type: str = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    q = db.query(CMSMedia)
    if media_type:
        q = q.filter(CMSMedia.media_type == media_type)
    total = q.count()
    items = q.order_by(CMSMedia.created_at.desc()).offset(offset).limit(limit).all()
    return MediaListResponse(items=[_media_to_item(m) for m in items], total=total)


@router.get("/media/{media_id}", response_model=MediaItem)
def get_media(
    media_id: str,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    media = db.query(CMSMedia).filter(CMSMedia.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    return _media_to_item(media)


@router.put("/media/{media_id}", response_model=MediaItem)
def update_media(
    media_id: str,
    req: MediaUpdate,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    media = db.query(CMSMedia).filter(CMSMedia.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    if req.alt_text is not None:
        media.alt_text = req.alt_text
    if req.caption is not None:
        media.caption = req.caption
    db.commit()
    db.refresh(media)
    return _media_to_item(media)


@router.delete("/media/{media_id}")
def delete_media(
    media_id: str,
    db: Session = Depends(get_db),
    user: AdminUser = Depends(get_current_user),
):
    media = db.query(CMSMedia).filter(CMSMedia.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    remove(media.url)  # best-effort: S3 object (prod) or local file (dev)
    db.delete(media)
    db.commit()
    return {"success": True}
