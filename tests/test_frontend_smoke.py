"""前端冒烟检查：扫描 UI HTML，拦截「脚本跑到 </html> 外」「标签不配对」「引用缺失的 CSS 类」这类低级错误。

这类错误 CI 里的 pytest（跑后端）测不到，只能靠这里静态扫描兜底。
"""
import pathlib
import re

UI = pathlib.Path(__file__).resolve().parent.parent / "app" / "static" / "ui"


def _html_files() -> list[pathlib.Path]:
    return sorted(UI.glob("*.html"))


def test_no_content_after_html_close() -> None:
    offenders = []
    for f in _html_files():
        t = f.read_text(encoding="utf-8")
        i = t.rfind("</html>")
        if i >= 0 and t[i + 7 :].strip():
            offenders.append(f.name)
    assert not offenders, f"</html> 之后还有内容（会被浏览器渲染成可见文本）: {offenders}"


def test_script_tags_balanced() -> None:
    offenders = []
    for f in _html_files():
        t = f.read_text(encoding="utf-8")
        if t.count("<script") != t.count("</script>"):
            offenders.append(f.name)
    assert not offenders, f"<script> 与 </script> 数量不配对: {offenders}"


def test_style_tags_balanced() -> None:
    offenders = []
    for f in _html_files():
        t = f.read_text(encoding="utf-8")
        if t.count("<style") != t.count("</style>"):
            offenders.append(f.name)
    assert not offenders, f"<style> 与 </style> 数量不配对: {offenders}"


def test_referenced_classes_exist_in_css() -> None:
    """HTML 里静态引用的 class 都必须在 style.css 有对应定义，杜绝「漏写样式」导致布局裸奔。"""
    css = (UI / "style.css").read_text(encoding="utf-8")
    css_classes = set(re.findall(r"\.([a-zA-Z][\w-]*)", css))
    # 纯 JS 钩子：evType/evContent/evFile 只用于 querySelector，样式来自 w-* 工具类 + 基础 input/select
    allowlist = {"evType", "evContent", "evFile"}
    offenders = set()
    for f in _html_files():
        t = f.read_text(encoding="utf-8")
        for cls in re.findall(r'class="([^"]+)"', t):
            for c in cls.split():
                if not c or c in css_classes or c in allowlist:
                    continue
                if any(ch in c for ch in ("${", "?", "===", "`", "(", ")")):
                    continue  # JS 模板字符串里的动态类
                offenders.add(f"{f.name}:.{c}")
    assert not offenders, f"HTML 引用了 style.css 里不存在的类: {sorted(offenders)}"
