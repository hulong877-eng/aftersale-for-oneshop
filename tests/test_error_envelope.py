"""错误信封契约：外部依赖不可用必须是 503，而不是兜底 500。

背景：限流/防重/分布式锁在 Redis 不可用时按 fail-closed 抛 ExternalDependencyException，
此前没有对应处理器，落进兜底 500（客户端会当成服务端 bug 无限重试）。
"""
from app.core.config import Settings
from app.domain.exceptions import ExternalDependencyException
from app.main import create_app


class _StubRequest:
    class url:  # noqa: N801 - 仅需最少的形状
        path = "/buyer/tickets"


async def test_dependency_exception_maps_to_503():
    app = create_app(Settings(env="test"))
    handler = app.exception_handlers[ExternalDependencyException]

    resp = await handler(_StubRequest(), ExternalDependencyException("redis", "限流依赖不可用，拒绝高风险操作"))

    assert resp.status_code == 503
    body = resp.body.decode("utf-8")
    assert "DEPENDENCY_UNAVAILABLE" in body
    assert "redis" in body
