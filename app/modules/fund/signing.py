"""资金回调验签（docs/03 模块7）：HMAC-SHA256 + 时间戳防重放"""
import hashlib
import hmac
import time


def compute_sign(fund_id: str, callback_id: str, status: str, timestamp: int, secret: str) -> str:
    raw = f"{fund_id}|{callback_id}|{status}|{timestamp}".encode()
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def verify_callback_sign(
    fund_id: str,
    callback_id: str,
    status: str,
    timestamp: int,
    sign: str,
    secret: str,
    tolerance_seconds: int = 300,
) -> bool:
    """验签 + 防重放：签名不匹配或时间戳偏差超窗口 → False（拒绝）"""
    if abs(int(time.time()) - timestamp) > tolerance_seconds:
        return False
    expect = compute_sign(fund_id, callback_id, status, timestamp, secret)
    return hmac.compare_digest(expect, sign)
