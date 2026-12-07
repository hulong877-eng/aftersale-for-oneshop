"""JWT 鉴权：签发与校验（PyJWT + bcrypt）"""
from datetime import timedelta

import bcrypt
import jwt

from app.core.config import get_settings
from app.core.time import utc_now
from app.domain.enums import OperatorRole

_ALGO = "HS256"


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


def create_access_token(
    sub: str, role: OperatorRole | str, expires_minutes: int | None = None
) -> str:
    settings = get_settings()
    now = utc_now()
    payload = {
        "sub": sub,
        "role": role.value if isinstance(role, OperatorRole) else role,
        "iat": now,
        "exp": now + timedelta(minutes=expires_minutes or settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=_ALGO)


def decode_token(token: str) -> dict:
    """校验失败抛 jwt.PyJWTError（调用方统一转 401）"""
    return jwt.decode(token, get_settings().jwt_secret, algorithms=[_ALGO])
