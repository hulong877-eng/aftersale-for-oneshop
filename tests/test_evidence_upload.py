"""证据图片上传：类型/大小校验 + sha256 内容寻址去重。"""
import hashlib
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.domain.exceptions import BusinessRuleViolation
from app.modules.evidence.upload import resolve_path, save_image

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
_JPEG = b"\xff\xd8\xff\xe0" + b"1" * 32


@pytest.fixture
def tmp_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(get_settings(), "upload_dir", str(tmp_path))
    return tmp_path


def test_save_image_writes_and_dedups(tmp_upload: Path) -> None:
    m1 = save_image(_PNG, "image/png")
    m2 = save_image(_PNG, "image/png")  # 相同内容 → 相同哈希，复用不重写

    assert m1["content_hash"] == m2["content_hash"]
    assert m1["path"] == m2["path"]
    assert m1["path"].exists()
    assert m1["content_hash"] == hashlib.sha256(_PNG).hexdigest()


def test_save_image_rejects_bad_type(tmp_upload: Path) -> None:
    with pytest.raises(BusinessRuleViolation):
        save_image(_PNG, "application/zip")


def test_resolve_path_roundtrip(tmp_upload: Path) -> None:
    m = save_image(_JPEG, "image/jpeg")
    p = resolve_path(m["content_hash"])
    assert p is not None and p.exists()


def test_resolve_path_rejects_invalid() -> None:
    assert resolve_path("not-a-hash") is None
    assert resolve_path("z" * 64) is None  # 非法字符
