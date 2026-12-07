"""证据图片落盘与内容寻址存储。

设计：
- 文件名 = sha256(内容)，天然去重：同一张图改文件名、换 URL 都骗不过去；
- 路径 = upload_dir/<前2位>/<sha256>.<ext>；
- 上传只校验类型/大小，返回 {url, content_hash}；读取走鉴权接口，不公开静态目录。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from app.core.config import get_settings
from app.domain.exceptions import BusinessRuleViolation

ALLOWED_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_HEX = frozenset("0123456789abcdef")


def _ext_for(content_type: str) -> str | None:
    return ALLOWED_TYPES.get((content_type or "").split(";")[0].strip().lower())


def save_image(content: bytes, content_type: str) -> dict:
    """落盘一张图片，返回 {content_hash, ext, path}。"""
    ext = _ext_for(content_type)
    if ext is None:
        raise BusinessRuleViolation("仅支持 jpg/png/webp 图片")
    if not content:
        raise BusinessRuleViolation("空文件")
    settings = get_settings()
    if len(content) > settings.upload_max_mb * 1024 * 1024:
        raise BusinessRuleViolation(f"图片超过 {settings.upload_max_mb}MB 上限")

    digest = hashlib.sha256(content).hexdigest()
    subdir = Path(settings.upload_dir) / digest[:2]
    subdir.mkdir(parents=True, exist_ok=True)
    path = subdir / f"{digest}{ext}"
    if not path.exists():  # 内容已存在则复用，天然去重
        path.write_bytes(content)
    return {"content_hash": digest, "ext": ext, "path": path}


def resolve_path(content_hash: str) -> Path | None:
    """按内容哈希找回文件路径；哈希不合法返回 None。"""
    if len(content_hash) != 64 or any(c not in _HEX for c in content_hash):
        return None
    subdir = Path(get_settings().upload_dir) / content_hash[:2]
    if not subdir.is_dir():
        return None
    for p in subdir.glob(f"{content_hash}.*"):
        return p
    return None
