"""Embedding 抽象层：默认 mock（离线、确定性），可切 Ollama / OpenAI 兼容接口。

为什么要抽象：设计文档 6.3 的向量检索依赖 1024 维 bge-m3 向量，但把"模型从哪来"
耦合进业务代码会让换模型变成改业务。这里只承诺三件事：
输入文本列表 → 等长的 1024 维归一化向量；同一 provider 内确定性；维度可校验。

mock 后端用 jieba 切词 + hashing trick（带符号）构造词袋向量：
它不是语义模型，但共享词越多的文本余弦相似度越高，足以让 RAG 链路、
评测断言与建索引流程在离线环境下真实跑通。
"""

from __future__ import annotations

import hashlib
import math
import time
from collections import Counter
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import httpx
import numpy as np

from app.core.config import get_settings
from app.services.tokenize import tokenize


class EmbeddingError(RuntimeError):
    """Embedding 后端不可用或返回非法维度。"""


@runtime_checkable
class Embedder(Protocol):
    """所有 embedding 后端实现的契约。"""

    dim: int

    async def embed(self, texts: Sequence[str], *, kind: str = "doc") -> list[list[float]]:
        """返回与 ``texts`` 等长的向量列表，每个向量 L2 归一化。"""


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    return vec if norm == 0.0 else vec / norm


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度；向量已归一化时等于点积，这里仍做通用实现。"""
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


class MockEmbedder:
    """离线确定性 embedding：jieba 词袋 + 带符号 hashing trick。

    ``kind`` 保留 query/doc 语义位：同一条文本按不同 kind 得到的向量不同，
    避免查询向量与文档向量在同一个空间里"作弊"地完全相同。
    """

    def __init__(self, dim: int = 1024) -> None:
        if dim <= 0:
            raise EmbeddingError(f"invalid dim: {dim}")
        self.dim = dim

    def _embed_one(self, text: str, kind: str) -> list[float]:
        vec = np.zeros(self.dim, dtype=np.float64)
        counts = Counter(tokenize(text))
        if not counts:
            return vec.tolist()
        for token, tf in counts.items():
            digest = hashlib.sha256(f"{kind}:{token}".encode()).digest()
            index = int.from_bytes(digest[:8], "big") % self.dim
            sign = 1.0 if digest[8] & 1 else -1.0
            # 亚线性词频加权，抑制高频词主导
            vec[index] += sign * (1.0 + math.log(tf))
        return _l2_normalize(vec).tolist()

    async def embed(self, texts: Sequence[str], *, kind: str = "doc") -> list[list[float]]:
        return [self._embed_one(t, kind) for t in texts]


class OllamaEmbedder:
    """本机 Ollama：``POST /api/embed``（bge-m3 等模型）。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        dim: int,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dim = dim
        self.timeout_s = timeout_s
        self._client = client

    async def _post(self, payload: dict) -> dict:
        client = self._client or httpx.AsyncClient(timeout=self.timeout_s)
        try:
            resp = await client.post(f"{self.base_url}/api/embed", json=payload)
            if resp.status_code == 404:
                raise EmbeddingError("ollama /api/embed not found（Ollama 版本过旧或模型未下载）")
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:  # 网络、超时、4xx/5xx 统一包装
            raise EmbeddingError(f"ollama embed failed: {exc}") from exc
        finally:
            if self._client is None:
                await client.aclose()

    async def embed(self, texts: Sequence[str], *, kind: str = "doc") -> list[list[float]]:
        if not texts:
            return []
        data = await self._post({"model": self.model, "input": list(texts)})
        vectors = data.get("embeddings") or []
        if len(vectors) != len(texts):
            raise EmbeddingError(f"expected {len(texts)} vectors, got {len(vectors)}")
        out: list[list[float]] = []
        for vec in vectors:
            if len(vec) != self.dim:
                raise EmbeddingError(f"dim mismatch: got {len(vec)}, expected {self.dim}")
            out.append(_l2_normalize(np.asarray(vec, dtype=np.float64)).tolist())
        return out


class OpenAIEmbedder:
    """OpenAI 兼容 ``POST {base_url}/embeddings``（vLLM / 云 API 均可）。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        dim: int,
        api_key: str = "EMPTY",
        timeout_s: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dim = dim
        self.api_key = api_key
        self.timeout_s = timeout_s

    async def embed(self, texts: Sequence[str], *, kind: str = "doc") -> list[list[float]]:
        if not texts:
            return []
        payload = {"model": self.model, "input": list(texts)}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(f"{self.base_url}/embeddings", json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"openai embed failed: {exc}") from exc
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        items = data.get("data") or []
        if len(items) != len(texts):
            raise EmbeddingError(f"expected {len(texts)} vectors, got {len(items)} (took {elapsed_ms}ms)")
        out: list[list[float]] = []
        for item in items:
            vec = item.get("embedding") or []
            if len(vec) != self.dim:
                raise EmbeddingError(f"dim mismatch: got {len(vec)}, expected {self.dim}")
            out.append(_l2_normalize(np.asarray(vec, dtype=np.float64)).tolist())
        return out


def build_embedder() -> Embedder:
    """按配置装配 embedding 后端。"""
    cfg = get_settings()
    if cfg.embedding_provider == "mock":
        return MockEmbedder(dim=cfg.embedding_dim)
    if cfg.embedding_provider == "ollama":
        return OllamaEmbedder(
            base_url=cfg.embedding_base_url,
            model=cfg.embedding_model,
            dim=cfg.embedding_dim,
            timeout_s=cfg.embedding_timeout_s,
        )
    if cfg.embedding_provider == "openai":
        return OpenAIEmbedder(
            base_url=cfg.llm_base_url,
            model=cfg.embedding_model,
            dim=cfg.embedding_dim,
            api_key=cfg.llm_api_key,
            timeout_s=cfg.embedding_timeout_s,
        )
    raise EmbeddingError(f"unknown embedding provider: {cfg.embedding_provider}")
