"""中文/中英混排切词：词法检索与 mock embedding 共用一处实现。

设计文档 6.3 采用 ``tsvector`` + GIN 做词法检索。Postgres 原生分词器不切中文，
所以切词放在应用层（jieba），再把结果写进 ``search_tsv``。这样不依赖自建
pg_jieba 镜像，也便于在 Windows + Docker 的开发机上保持一致。
"""

from __future__ import annotations

import re
from functools import lru_cache

import jieba

# 词法切分：ASCII 标识符（db-01.primary、node_filesystem_avail_bytes、http_503）
# 整体保留，CJK 连续片段交给 jieba。分隔符放在标识符内部，避免 "db-01" 被拆成 db/01。
_SEGMENT = re.compile(r"[A-Za-z0-9_]+(?:[.\-][A-Za-z0-9_]+)*|[\u4e00-\u9fff]+")
_CJK = re.compile(r"[\u4e00-\u9fff]")
# 停用词：中文虚词 + 英文常见词，避免它们主导词法相似度
_STOPWORDS = frozenset(
    [
        "的",
        "了",
        "是",
        "在",
        "和",
        "与",
        "及",
        "或",
        "就",
        "都",
        "而",
        "也",
        "还",
        "被",
        "把",
        "对",
        "从",
        "到",
        "为",
        "于",
        "上",
        "下",
        "里",
        "中",
        "个",
        "这",
        "那",
        "有",
        "无",
        "不",
        "没",
        "很",
        "太",
        "又",
        "再",
        "只",
        "但",
        "因为",
        "所以",
        "如果",
        "然后",
        "已经",
        "可以",
        "需要",
        "the",
        "a",
        "an",
        "of",
        "to",
        "in",
        "on",
        "for",
        "and",
        "or",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "with",
        "by",
        "at",
        "from",
        "as",
        "it",
        "this",
        "that",
    ]
)


@lru_cache(maxsize=1)
def _warmup() -> bool:
    """首次调用 jieba 会加载词典（约 1 秒），预热一次避免首个请求超时。"""
    jieba.initialize()
    return True


def tokenize(text: str) -> list[str]:
    """切词并过滤停用词，保持出现顺序与重复（重复是词频信息）。"""
    if not text:
        return []
    _warmup()
    tokens: list[str] = []
    for match in _SEGMENT.finditer(text):
        chunk = match.group(0)
        parts = jieba.lcut_for_search(chunk) if _CJK.search(chunk) else [chunk]
        for part in parts:
            token = part.strip(".-")
            if not token or token.lower() in _STOPWORDS:
                continue
            tokens.append(token.lower() if token.isascii() else token)
    return tokens


def to_tsvector_input(text: str) -> str:
    """把文本转成可直接喂给 ``to_tsvector('simple', ...)`` 的空格分隔串。

    用 ``simple`` 配置而不是 ``english``：后者会做词干化与停用词处理，
    对已经由 jieba 切好的中文词只会帮倒忙。
    """
    return " ".join(tokenize(text))
