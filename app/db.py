"""数据库连接：SQLAlchemy 2.0 async + asyncpg。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()

engine = create_async_engine(_settings.database_url, pool_size=5, max_overflow=5, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def ping_db() -> tuple[bool, str]:
    try:
        async with engine.connect() as conn:
            version = (await conn.execute(text("select version()"))).scalar_one()
        return True, str(version)
    except Exception as exc:  # noqa: BLE001 - 健康检查要返回原因而不是抛异常
        return False, f"{type(exc).__name__}: {exc}"


async def redis_ping() -> tuple[bool, str]:
    import redis.asyncio as aioredis

    client = aioredis.from_url(_settings.redis_url)
    try:
        return True, str(await client.ping())
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        await client.aclose()
