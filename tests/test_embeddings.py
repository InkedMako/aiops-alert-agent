"""切词与 embedding 抽象层单测（离线，不依赖任何模型权重）。"""

from __future__ import annotations

import math

import pytest

from app.core.config import get_settings
from app.services.embeddings import Embedder, MockEmbedder, build_embedder, cosine
from app.services.tokenize import to_tsvector_input, tokenize


def test_tokenize_splits_chinese_and_drops_stopwords() -> None:
    tokens = tokenize("数据库的磁盘空间不足，导致写入失败")
    assert "数据库" in tokens or "数据" in tokens
    assert "的" not in tokens
    assert "磁盘" in tokens


def test_tokenize_keeps_repeats_and_lowercases_ascii() -> None:
    tokens = tokenize("DiskFull diskfull DISKFULL")
    assert tokens.count("diskfull") == 3


def test_tokenize_handles_identifiers() -> None:
    tokens = tokenize("check db-01.primary error_code=503")
    assert any(t.startswith("db-01") for t in tokens)
    assert "503" in tokens


def test_to_tsvector_input_is_space_joined() -> None:
    out = to_tsvector_input("磁盘 写入 失败")
    assert out == " ".join(tokenize("磁盘 写入 失败"))
    assert "  " not in out


def test_empty_input() -> None:
    assert tokenize("") == []
    assert to_tsvector_input("") == ""


async def test_mock_embedder_dim_and_norm() -> None:
    embedder = MockEmbedder(dim=64)
    [vec] = await embedder.embed(["数据库磁盘满"])
    assert len(vec) == 64
    assert math.isclose(math.sqrt(sum(x * x for x in vec)), 1.0, rel_tol=1e-9)


async def test_mock_embedder_is_deterministic() -> None:
    embedder = MockEmbedder(dim=128)
    a = (await embedder.embed(["磁盘 满"]))[0]
    b = (await embedder.embed(["磁盘 满"]))[0]
    assert a == b


async def test_mock_embedder_separates_query_and_doc_kinds() -> None:
    embedder = MockEmbedder(dim=128)
    doc = (await embedder.embed(["磁盘 满"], kind="doc"))[0]
    query = (await embedder.embed(["磁盘 满"], kind="query"))[0]
    assert cosine(doc, query) < 0.99


async def test_mock_embedder_ranks_related_text_higher() -> None:
    embedder = MockEmbedder(dim=512)
    base, related, unrelated = await embedder.embed(
        ["数据库磁盘空间不足导致写入失败", "磁盘空间不足 写入失败", "网络抖动导致连接超时"]
    )
    assert cosine(base, related) > cosine(base, unrelated)


async def test_mock_embedder_empty_text_gives_zero_vector() -> None:
    [vec] = await MockEmbedder(dim=8).embed([""])
    assert vec == [0.0] * 8
    assert cosine(vec, vec) == 0.0


async def test_mock_embedder_batch_shape() -> None:
    embedder = MockEmbedder(dim=32)
    vecs = await embedder.embed(["a", "b", "c"])
    assert len(vecs) == 3
    assert all(len(v) == 32 for v in vecs)


def test_build_embedder_defaults_to_mock() -> None:
    get_settings.cache_clear()
    try:
        embedder = build_embedder()
        assert isinstance(embedder, MockEmbedder)
        assert isinstance(embedder, Embedder)
        assert embedder.dim == get_settings().embedding_dim
    finally:
        get_settings.cache_clear()


async def test_cosine_bounds() -> None:
    assert cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert cosine([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert cosine([0, 0], [1, 0]) == 0.0
