"""时间源门禁：业务代码禁止直调 datetime.now / datetime.utcnow，必须走 app.core.time。"""
import pathlib


def test_no_raw_datetime_now_in_business_code() -> None:
    allowed = {"app/core/time.py"}
    offenders: list[str] = []
    for f in pathlib.Path("app").rglob("*.py"):
        rel = f.as_posix()
        if rel in allowed:
            continue
        text = f.read_text(encoding="utf-8")
        if "datetime.now(" in text or "datetime.utcnow(" in text:
            offenders.append(rel)
    assert not offenders, (
        "以下文件直调 datetime.now/utcnow，请改用 app.core.time 的 utc_now()/utc_now_naive()：\n"
        + "\n".join(offenders)
    )
