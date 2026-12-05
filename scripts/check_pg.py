"""连通性与扩展自检：Postgres(pgvector) + Redis。

用法：.venv\\Scripts\\python.exe scripts\\check_pg.py
"""

from __future__ import annotations

import asyncio

import asyncpg
import redis.asyncio as aioredis

from app.core.config import get_settings


async def check_postgres() -> int:
    cfg = get_settings()
    dsn = cfg.database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn=dsn, timeout=15)
    try:
        version = await conn.fetchval("select version()")
        print("postgres:", version.split(",")[0])
        await conn.execute("create extension if not exists vector")
        ext = await conn.fetchval("select extversion from pg_extension where extname = 'vector'")
        print("pgvector installed:", ext)
        dist = await conn.fetchval("select '[1,2,3]'::vector <-> '[1,2,4]'::vector")
        print("vector operator <-> ok:", round(float(dist), 6))
        ts = await conn.fetchval("select to_tsvector('simple', 'disk full on db-01')")
        print("tsvector ok:", ts)
    finally:
        await conn.close()
    return 0


async def check_redis() -> int:
    cfg = get_settings()
    client = aioredis.from_url(cfg.redis_url, decode_responses=True)
    try:
        print("redis ping:", await client.ping())
        await client.set("smoke:key", "1", ex=10)
        print("redis set/get:", await client.get("smoke:key"))
        await client.delete("smoke:key")
    finally:
        await client.aclose()
    return 0


async def main() -> int:
    rc = await check_postgres()
    rc |= await check_redis()
    return rc


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
