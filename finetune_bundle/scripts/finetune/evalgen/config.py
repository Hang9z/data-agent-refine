"""评测集生成器的连接与常量配置。

所有凭据从环境变量读取，未设置时回落到当前开发环境默认值。
生产或他人环境运行时必须显式注入，避免凭据写死在代码里。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class DorisConfig:
    host: str
    port: int
    user: str
    password: str
    database: str


@dataclass(frozen=True)
class MetaDbConfig:
    host: str
    port: int
    user: str
    password: str
    database: str


@dataclass(frozen=True)
class EsConfig:
    host: str
    port: int


@dataclass(frozen=True)
class EmbeddingConfig:
    """向量召回使用的嵌入模型配置。

    mode:
      local —— 本地 sentence-transformers 加载 BAAI/bge-m3
      api   —— OpenAI 兼容接口（SiliconFlow / Cloudflare Workers AI 等）
      none  —— 不做向量召回，只走全文通道
    """

    mode: str
    model: str
    base_url: str
    api_key: str
    dimension: int


def load_doris_config() -> DorisConfig:
    return DorisConfig(
        host=os.getenv("EVAL_DORIS_HOST", "49.233.222.15"),
        port=int(os.getenv("EVAL_DORIS_PORT", "9030")),
        user=os.getenv("EVAL_DORIS_USER", "atguigu"),
        password=os.getenv("EVAL_DORIS_PASSWORD", "123123"),
        database=os.getenv("EVAL_DORIS_DATABASE", "ecommerce"),
    )


def load_meta_config() -> MetaDbConfig:
    return MetaDbConfig(
        host=os.getenv("EVAL_META_HOST", "49.233.222.15"),
        port=int(os.getenv("EVAL_META_PORT", "5432")),
        user=os.getenv("EVAL_META_USER", "atguigu"),
        password=os.getenv("EVAL_META_PASSWORD", "123123"),
        database=os.getenv("EVAL_META_DATABASE", "meta"),
    )


def load_es_config() -> EsConfig:
    return EsConfig(
        host=os.getenv("EVAL_ES_HOST", "49.233.222.15"),
        port=int(os.getenv("EVAL_ES_PORT", "9200")),
    )


def load_embedding_config() -> EmbeddingConfig:
    return EmbeddingConfig(
        mode=os.getenv("EVAL_EMBEDDING_MODE", "local"),
        model=os.getenv("EVAL_EMBEDDING_MODEL", "BAAI/bge-m3"),
        base_url=os.getenv("EVAL_EMBEDDING_BASE_URL", ""),
        api_key=os.getenv("EVAL_EMBEDDING_API_KEY", ""),
        dimension=int(os.getenv("EVAL_EMBEDDING_DIM", "1024")),
    )


# ---------------------------------------------------------------------------
# 以下常量必须与 app/metadata/services/search.py 保持一致，改动需同步两处。
# ---------------------------------------------------------------------------

RRF_K = 60
INDEX_SEARCH_LIMIT_MULTIPLIER = 3
MAX_RANKED_CONTEXT_COLUMNS = 30
COLUMN_EXAMPLE_LIMIT = 3

EXACT_TEXT_BOOSTS: dict[str, float] = {
    "name": 8.0,
    "alias": 6.0,
    "description": 4.0,
}

VECTOR_SCORE_THRESHOLD = 0.6
VALUE_SCORE_THRESHOLD = 0.6

COLUMN_INDEX = "data-agent-column"
METRIC_INDEX = "data-agent-metric"
VALUE_INDEX = "data-agent-value"

# 数据时间范围，生成时间条件时不得越界
DATA_START = "2026-01-01"
DATA_END = "2026-08-31"
