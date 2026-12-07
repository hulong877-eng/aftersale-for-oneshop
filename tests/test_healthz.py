"""冒烟测试：应用可启动，健康检查可用（不依赖基础设施）"""
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
async def client():
    settings = Settings(env="test")
    app = create_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_healthz(client):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.mysql
async def test_readyz(client):
    resp = await client.get("/readyz")
    assert resp.status_code == 200


async def test_metrics(client):
    resp = await client.get("/metrics", follow_redirects=True)
    assert resp.status_code == 200
    # Prometheus 文本格式标记；进程级指标仅 Linux(/proc) 环境注册，故不断言具体指标名
    assert "# TYPE" in resp.text


async def test_ui_pages_served(client):
    for path in ("/", "/ui/index.html", "/ui/cs.html", "/ui/ops.html", "/ui/style.css", "/ui/api.js"):
        resp = await client.get(path, follow_redirects=True)
        assert resp.status_code == 200, path
