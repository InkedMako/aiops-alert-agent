"""建库脚本：创建扩展 + 全部表 + 索引，并把模型里新增的列补到已有表上。

用法：.venv\\Scripts\\python.exe scripts\\init_db.py [--drop]

``--drop`` 只接受环境变量 ``ALLOW_DROP=1`` 时才生效，避免误删本地数据。

``create_all`` 只建缺的**表**、不补缺的**列**，所以这里额外做一次"列同步"：对已有表
按模型补 ``ADD COLUMN IF NOT EXISTS``（只补可空列，NOT NULL 无默认值的会打印出来要求手工迁移）。
这是 alembic 落地前的过渡手段，不是长期方案。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import asyncpg
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateIndex

from app import models  # noqa: F401  注册全部表
from app.core.config import get_settings
from app.db import Base


async def _ensure_extensions() -> None:
    cfg = get_settings()
    dsn = cfg.database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn=dsn, timeout=15)
    try:
        await conn.execute("create extension if not exists vector")
        version = await conn.fetchval("select extversion from pg_extension where extname = 'vector'")
        print(f"pgvector ready: {version}")
    finally:
        await conn.close()


async def _sync_columns(engine) -> None:
    """给已有表补上模型新增的列（可空列直接补；NOT NULL 列必须有 server_default）。"""

    def _plan(conn) -> tuple[list[str], list[str]]:
        inspector = sa_inspect(conn)
        existing_tables = set(inspector.get_table_names())
        statements: list[str] = []
        skipped: list[str] = []
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in have:
                    continue
                default_sql = ""
                if column.server_default is not None:
                    arg = getattr(column.server_default, "arg", None)
                    text_sql = getattr(arg, "text", None)
                    if text_sql is not None:
                        default_sql = f" DEFAULT {text_sql}"
                if not column.nullable and not default_sql:
                    skipped.append(f"{table.name}.{column.name}")
                    continue
                not_null = " NOT NULL" if not column.nullable else ""
                col_type = column.type.compile(dialect=conn.dialect)
                statements.append(
                    f'ALTER TABLE "{table.name}" ADD COLUMN IF NOT EXISTS '
                    f'"{column.name}" {col_type}{default_sql}{not_null}'
                )
                if column.index:
                    statements.append(
                        f'CREATE INDEX IF NOT EXISTS "ix_{table.name}_{column.name}" '
                        f'ON "{table.name}" ("{column.name}")'
                    )
        return statements, skipped

    async with engine.begin() as conn:
        statements, skipped = await conn.run_sync(_plan)
        for stmt in statements:
            await conn.execute(text(stmt))
        print(f"column sync: {len(statements)} statement(s) applied")
        for stmt in statements:
            print(f"  - {stmt}")
        if skipped:
            print(f"column sync: {len(skipped)} column(s) need manual migration (NOT NULL, no default)")
            for item in skipped:
                print(f"  ! {item}")


async def _sync_indexes(engine) -> None:
    """给已有表补上模型里声明、但库里还没有的索引（含部分唯一索引）。"""

    def _plan(conn) -> list[str]:
        rows = conn.execute(text("select indexname from pg_indexes where schemaname = 'public'")).fetchall()
        existing = {row[0] for row in rows}
        statements: list[str] = []
        for table in Base.metadata.sorted_tables:
            for index in table.indexes:
                if not index.name or index.name in existing:
                    continue
                statements.append(str(CreateIndex(index).compile(dialect=conn.dialect)))
        return statements

    async with engine.begin() as conn:
        statements = await conn.run_sync(_plan)
        for stmt in statements:
            await conn.execute(text(stmt))
        if statements:
            print(f"index sync: {len(statements)} index(es) created")
            for stmt in statements:
                print(f"  - {stmt}")


_AUDIT_ROWS = [
    """
    create or replace function audit_log_append_only() returns trigger as $$
    begin
      if coalesce(current_setting('app.audit_append_only', true), 'on') = 'off' then
        return case when tg_op = 'DELETE' then old else new end;
      end if;
      raise exception 'audit_log is append-only (% blocked; set app.audit_append_only=off for maintenance)', tg_op;
    end;
    $$ language plpgsql
    """,
    "drop trigger if exists trg_audit_log_append_only on audit_log",
    """
    create trigger trg_audit_log_append_only
    before update or delete on audit_log
    for each row execute function audit_log_append_only()
    """,
]


async def _ensure_audit_trigger(engine) -> None:
    """审计表只允许 INSERT：UPDATE/DELETE 由 DB 触发器拒绝。

    维护/清理场景可以 `set local app.audit_append_only = 'off'` 临时放行，
    默认永远开启 —— 应用层写错代码删审计，也会在这里被拦住。
    """
    async with engine.begin() as conn:
        for stmt in _AUDIT_ROWS:
            await conn.execute(text(stmt))
    print("audit trigger: append-only guard ensured")


async def _create_tables(drop: bool) -> None:
    cfg = get_settings()
    engine = create_async_engine(cfg.database_url, echo=False)
    try:
        async with engine.begin() as conn:
            if drop:
                await conn.run_sync(Base.metadata.drop_all)
                print("dropped all tables")
            await conn.run_sync(Base.metadata.create_all)
            rows = await conn.execute(
                text(
                    "select table_name from information_schema.tables "
                    "where table_schema = 'public' order by table_name"
                )
            )
            tables = [r[0] for r in rows]
            print(f"tables ({len(tables)}): {', '.join(tables)}")
            idx = await conn.execute(
                text(
                    "select indexname from pg_indexes where schemaname = 'public' "
                    "and indexname like 'ix_%' order by indexname"
                )
            )
            names = [r[0] for r in idx]
            print(f"custom indexes ({len(names)}): {', '.join(names)}")
        # 已有表补列：create_all 不会给老表加列，这里按模型差值补
        await _sync_columns(engine)
        await _sync_indexes(engine)
        await _ensure_audit_trigger(engine)
    finally:
        await engine.dispose()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--drop", action="store_true", help="先删表再重建（需 ALLOW_DROP=1）")
    args = parser.parse_args()

    drop = args.drop
    if drop and os.environ.get("ALLOW_DROP") != "1":
        print("refused: --drop requires ALLOW_DROP=1", file=sys.stderr)
        return 2

    await _ensure_extensions()
    await _create_tables(drop=drop)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
