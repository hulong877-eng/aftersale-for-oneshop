"""FastAPI 装配入口：M0 骨架（healthz / readyz / metrics，业务路由随 M1+ 挂载）"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import ProcessCollector, make_asgi_app
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings, get_settings
from app.core.logging import get_logger, setup_logging
from app.domain.exceptions import (
    BusinessRuleViolation,
    DomainException,
    ExternalDependencyException,
    ForbiddenException,
    IllegalTransitionException,
    OptimisticLockException,
    RateLimitedException,
    TicketNotFoundException,
)
from app.infrastructure.events import build_publisher
from app.infrastructure.rate_limit import OrderDedup, RedisLock, TokenBucketLimiter
from app.infrastructure.redis_store import RedisStore
from app.modules.ops.breaker import CircuitOpenException

log = get_logger(__name__)

# 进程级指标（CPU/内存）。新版 prometheus-client 会默认注册同名 collector，
# 重复注册会抛 DuplicateTimeseries 直接把进程带崩，所以这里容忍已注册。
try:
    ProcessCollector()
except ValueError:  # already registered
    log.debug("ProcessCollector already registered, skip")


# 领域异常 → HTTP 状态码（docs/03 §7.1 错误信封 {code,message,detail}）
_DOMAIN_STATUS: dict[type[DomainException], int] = {
    ForbiddenException: 403,
    TicketNotFoundException: 404,
    IllegalTransitionException: 409,
    OptimisticLockException: 409,
    BusinessRuleViolation: 422,
    RateLimitedException: 429,
}


def _register_exception_handlers(app: FastAPI) -> None:
    from app.infrastructure.metrics import system_errors_total

    @app.exception_handler(DomainException)
    async def domain_handler(request: Request, exc: DomainException) -> JSONResponse:
        system_errors_total.labels(layer="business").inc()
        return JSONResponse(
            status_code=_DOMAIN_STATUS.get(type(exc), 400),
            content={"code": exc.code, "message": exc.message, "detail": exc.detail},
        )

    @app.exception_handler(ExternalDependencyException)
    async def dependency_handler(request: Request, exc: ExternalDependencyException) -> JSONResponse:
        """依赖不可用 → 503（此前落到兜底 500，客户端会当成"服务端 bug"重试风暴）"""
        system_errors_total.labels(layer="dependency").inc()
        log.warning("dependency unavailable (%s) on %s: %s", exc.dependency, request.url.path, exc)
        return JSONResponse(
            status_code=503,
            content={
                "code": "DEPENDENCY_UNAVAILABLE",
                "message": f"依赖服务暂不可用（{exc.dependency}），请稍后重试",
                "detail": {"dependency": exc.dependency, "retryable": exc.retryable},
            },
        )

    @app.exception_handler(IntegrityError)
    async def integrity_handler(request: Request, exc: IntegrityError) -> JSONResponse:
        system_errors_total.labels(layer="system").inc()
        log.warning("integrity error: %s", exc.orig)
        return JSONResponse(
            status_code=409,
            content={"code": "CONFLICT", "message": "数据冲突（并发写入/重复提交），请重试"},
        )

    @app.exception_handler(CircuitOpenException)
    async def circuit_handler(request: Request, exc: CircuitOpenException) -> JSONResponse:
        system_errors_total.labels(layer="circuit").inc()
        log.warning("circuit open, reject request: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"code": "CIRCUIT_OPEN", "message": str(exc)},
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        system_errors_total.labels(layer="system").inc()
        logging.getLogger(__name__).exception("unhandled error on %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"code": "INTERNAL", "message": "系统繁忙，请稍后再试"},
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings.env)
        log.info("app starting env=%s", settings.env)
        yield
        from app.modules.fund.client import close_fund_client
        from app.modules.notify.client import close_notify_client
        from app.modules.verify.clients import close_upstream_clients

        await close_upstream_clients()
        await close_fund_client()
        await close_notify_client()
        log.info("app stopped")

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    _register_exception_handlers(app)

    # 应用级状态注入（依赖 get_app_settings / get_publisher 读取）
    app.state.settings = settings
    app.state.publisher = build_publisher(settings)
    # Redis 组件：限流/防重/锁（Redis 不可用时各自降级，见 infrastructure/rate_limit.py）
    app.state.redis_store = RedisStore(settings.redis_url)
    app.state.rate_limiter = TokenBucketLimiter(app.state.redis_store)
    app.state.order_dedup = OrderDedup(app.state.redis_store)
    app.state.locker = RedisLock(app.state.redis_store)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        """存活探针：不依赖基础设施（进程活着即 200）"""
        return {"status": "ok", "env": settings.env}

    @app.get("/readyz", tags=["ops"])
    async def readyz() -> JSONResponse:
        """就绪探针：真实探测 DB / Redis（MQ 缺失不阻塞就绪，事件由 outbox 兜底）"""
        import asyncio

        from sqlalchemy import text

        from app.infrastructure.db import SessionLocal

        checks: dict[str, str] = {}
        ok = True
        try:
            async with SessionLocal() as session:
                await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=2)
            checks["db"] = "ok"
        except Exception:
            checks["db"] = "down"
            ok = False
        try:
            await asyncio.wait_for(app.state.redis_store.get("readyz:ping"), timeout=2)
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "down"  # Redis 可降级，不阻塞就绪
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ok" if ok else "degraded", "env": settings.env, "checks": checks},
        )

    # Prometheus 指标（/metrics）
    app.mount("/metrics", make_asgi_app())

    # 演示 UI（纯静态：买家端/客服工作台/风控运营台）
    _ui_dir = Path(__file__).parent / "static" / "ui"
    if _ui_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=str(_ui_dir), html=True), name="ui")

        @app.get("/", include_in_schema=False)
        async def index_redirect() -> RedirectResponse:
            return RedirectResponse(url="/ui/index.html")

    # 业务路由挂载点（M1+ 逐个启用）
    from app.api.router import api_router

    app.include_router(api_router, prefix="/api/v1")

    # 启动自检：事件契约（每个事件有消费者、通知事件有模板）
    from app.consumers.specs import validate_event_contracts

    validate_event_contracts()

    return app


app = create_app()
