"""FastAPI 入口：健康检查 + 指标 + 告警接入。编排逻辑在 services/ 里，逐步补齐。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from app.api.approvals import router as approvals_router
from app.api.audit import router as audit_router
from app.api.incidents import router as incidents_router
from app.api.plans import router as plans_router
from app.api.stats import router as stats_router
from app.api.webhook import router as webhook_router
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.metrics import HTTP_LATENCY, HTTP_REQUESTS, refresh_gauges, render_metrics
from app.db import engine, ping_db, redis_ping, session_scope

settings = get_settings()
configure_logging(settings.log_level)
log = get_logger("app.main")

# 指标端点自身不计入指标，避免抓取流量污染 P99
_UNMETERED_PATHS = frozenset({"/metrics", "/healthz"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("startup", llm_base_url=settings.llm_base_url, llm_model=settings.llm_model)
    yield
    await engine.dispose()
    log.info("shutdown")


app = FastAPI(title="AIOps 告警处置 Agent", version="0.1.0", lifespan=lifespan)
app.include_router(webhook_router)
app.include_router(approvals_router)
app.include_router(plans_router)
app.include_router(incidents_router)
app.include_router(stats_router)
app.include_router(audit_router)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """记录请求数、耗时与状态码。路由模板不可用时退化为原始 path。"""
    if request.url.path in _UNMETERED_PATHS:
        return await call_next(request)
    with HTTP_LATENCY.labels(path=request.url.path).time():
        response = await call_next(request)
    HTTP_REQUESTS.labels(method=request.method, path=request.url.path, status=str(response.status_code)).inc()
    return response


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """进程存活即可。用于容器 / 压测探活。"""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    """依赖就绪检查：Postgres + Redis。任一不可用返回 503（探针据此摘流量）。"""
    db_ok, db_info = await ping_db()
    redis_ok, redis_info = await redis_ping()
    ready = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ok" if ready else "degraded",
            "postgres": {"ok": db_ok, "info": db_info},
            "redis": {"ok": redis_ok, "info": redis_info},
        },
    )


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus 抓取端点。

    抓取时从库里刷新"当前有多少工单在各状态"的 gauge：队列/在途指标如果靠内存维护，
    进程重启就归零，那是指标骗人。DB 不可用时退化为上一次的值，不影响抓取。
    """
    try:
        async with session_scope() as session:
            await refresh_gauges(session)
    except Exception as exc:  # noqa: BLE001 —— 抓取失败不能 500
        log.warning("metrics_refresh_failed", error=str(exc))
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)
