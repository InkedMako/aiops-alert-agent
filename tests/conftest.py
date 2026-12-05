"""测试公共夹具。

三件事：
1. 测试一律走 mock 模型（``LLM_PROVIDER=mock`` 在导入 app 之前设置）——单测不允许
   偷偷打真实 API，也不允许因为没 key 就跳过逻辑；真实链路由 ``scripts/demo_chain.py`` 验。
2. 每个测试结束后释放数据库连接池——pytest-asyncio 每个用例一个新事件循环，
   连接池跨循环复用会导致 ``Event loop is closed`` 这类假失败。
3. 需要数据库的用例用 ``db_required`` 显式声明，PG 没起时跳过而不是报错。
"""

from __future__ import annotations

import os

os.environ.setdefault("LLM_PROVIDER", "mock")

import pytest

from app.db import engine, ping_db


@pytest.fixture(autouse=True)
async def _dispose_engine_after_test():
    yield
    await engine.dispose()


@pytest.fixture
async def db_required():
    ok, info = await ping_db()
    if not ok:
        pytest.skip(f"需要 PostgreSQL（docker compose up -d db）：{info}")
    return True
