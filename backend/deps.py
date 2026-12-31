import json
import urllib.request
from urllib.error import URLError

from auth import decode_token
from database import get_db
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from models import AdminUser
from sqlalchemy.orm import Session

from config import MAIN_API_URL as MAIN_API

security = HTTPBearer()


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
) -> AdminUser:
    payload = decode_token(credentials.credentials)
    if payload:
        user = db.query(AdminUser).filter(AdminUser.id == payload["sub"]).first()
        if user:
            return user

    web_user = _validate_pf_token(credentials.credentials, db)
    if web_user:
        return web_user

    raise HTTPException(status_code=401, detail="Invalid or expired token")

def require_admin(user: AdminUser = Depends(get_current_user)) -> AdminUser:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return user

def _validate_pf_token(token: str, db: Session):
    try:
        req = urllib.request.Request(  # noqa: S310
            MAIN_API + "/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            data = json.loads(r.read())
        if not isinstance(data, dict):
            return None
        user = data.get("user")
        if not isinstance(user, dict):
            user = {}
        email = str(data.get("email") or user.get("email") or "").strip()
        role = str(data.get("role") or user.get("role") or "user").strip().lower()
        display_name = data.get("display_name") or user.get("display_name") or (email.split("@")[0] if email else "")
        if not email:
            return None
        # SECURITY: only main-app admins may use a web token against the CMS.
        if role != "admin":
            return None
        existing = db.query(AdminUser).filter(AdminUser.email == email).first()
        if existing:
            return existing
        user = AdminUser(email=email, password_hash="", display_name=display_name, role="admin")
        db.add(user)
        db.commit()
        return user
    except (URLError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return None
