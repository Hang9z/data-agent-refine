"""复刻 app/metadata/services/search.py 的语义召回链路。

为什么要复刻而不是直接调用项目代码：评测集要固定「模型看到的上下文」，
把召回结果固化进数据集，避免评测时检索波动污染 SQL 生成能力的测量。
因此这里的逻辑必须与线上逐行对齐，任何常量改动都要同步两侧。

召回链路：
  1. 按 terms 做全文检索（dis_max：精确 name/alias/description + 短语 + 分词）
  2. 按 terms 的向量做 KNN 检索（可选，依赖嵌入模型）
  3. 字段值索引按关键词字面匹配
  4. 各类资源内部用 RRF 融合排名，截断并按类型内最高分归一化
  5. 字段上下文补齐：指标依赖字段、值所属字段、外键与引用目标、表主键
"""

from __future__ import annotations

import logging
from typing import Any

import requests
from elasticsearch import Elasticsearch

from .catalog import Catalog, ColumnKey, column_resource_key
from .config import (
    COLUMN_EXAMPLE_LIMIT,
    COLUMN_INDEX,
    EXACT_TEXT_BOOSTS,
    INDEX_SEARCH_LIMIT_MULTIPLIER,
    MAX_RANKED_CONTEXT_COLUMNS,
    METRIC_INDEX,
    RRF_K,
    VALUE_INDEX,
    VALUE_SCORE_THRESHOLD,
    VECTOR_SCORE_THRESHOLD,
    EmbeddingConfig,
    EsConfig,
)

logger = logging.getLogger(__name__)

DIRECT_MATCH = "direct_match"
METRIC_DEPENDENCY = "metric_dependency"
VALUE_OWNER = "value_owner"
FOREIGN_KEY = "foreign_key"
REFERENCE_TARGET = "reference_target"
PRIMARY_KEY = "primary_key"

# 只有这两类占用 30 个截断名额
_LIMITED_REASONS = frozenset({DIRECT_MATCH, METRIC_DEPENDENCY})


class Embedder:
    """嵌入模型封装，支持本地 bge-m3、OpenAI 兼容接口、以及关闭向量召回。"""

    def __init__(self, cfg: EmbeddingConfig) -> None:
        self.mode = cfg.mode
        self._cfg = cfg
        self._model: Any = None
        if self.mode == "local":
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(cfg.model)

    @property
    def enabled(self) -> bool:
        return self.mode in ("local", "api")

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.mode == "local":
            vectors = self._model.encode(
                texts, normalize_embeddings=True, show_progress_bar=False
            )
            return [list(map(float, v)) for v in vectors]
        if self.mode == "api":
            response = requests.post(
                f"{self._cfg.base_url.rstrip('/')}/embeddings",
                headers={"Authorization": f"Bearer {self._cfg.api_key}"},
                json={"model": self._cfg.model, "input": texts},
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json()
            return [item["embedding"] for item in payload["data"]]
        raise RuntimeError("向量召回已关闭")


class RecallService:
    """对单个 catalog 执行确定性召回，返回与线上同构的响应字典。"""

    def __init__(
        self,
        catalog: Catalog,
        es_cfg: EsConfig,
        embedding_cfg: EmbeddingConfig,
    ) -> None:
        self._catalog = catalog
        self._es = Elasticsearch(
            f"http://{es_cfg.host}:{es_cfg.port}", request_timeout=30
        )
        self._embedder = Embedder(embedding_cfg)

    @property
    def recall_mode(self) -> str:
        return "fulltext+vector" if self._embedder.enabled else "fulltext_only"

    # -- 索引层检索 ---------------------------------------------------------

    def _search_text(self, index: str, query: str, resource_keys: list[str], limit: int) -> list[dict]:
        exact_queries = [
            {
                "bool": {
                    "filter": [{"term": {"text_type": text_type}}],
                    "must": [
                        {
                            "term": {
                                "text.raw": {"value": query, "case_insensitive": True}
                            }
                        }
                    ],
                    "boost": boost,
                }
            }
            for text_type, boost in EXACT_TEXT_BOOSTS.items()
        ]
        text_query: dict[str, Any] = {
            "dis_max": {
                "queries": [
                    *exact_queries,
                    {"match_phrase": {"text": {"query": query, "boost": 2.0}}},
                    {"match": {"text": query}},
                ]
            }
        }
        body = {
            "_source": ["payload"],
            "query": {
                "bool": {
                    "must": [text_query],
                    "filter": [{"terms": {"resource_key": resource_keys}}],
                }
            },
            "size": limit,
        }
        result = self._es.search(index=index, body=body)
        return result["hits"]["hits"]

    def _search_vector(
        self, index: str, embedding: list[float], resource_keys: list[str], limit: int
    ) -> list[dict]:
        body = {
            "_source": ["payload"],
            "knn": {
                "field": "embedding",
                "query_vector": embedding,
                "k": limit,
                "num_candidates": min(10_000, max(100, limit * 10)),
                "similarity": VECTOR_SCORE_THRESHOLD,
                "filter": {"terms": {"resource_key": resource_keys}},
            },
            "size": limit,
        }
        result = self._es.search(index=index, body=body)
        return result["hits"]["hits"]

    def _search_value(self, keyword: str, resource_keys: list[str], limit: int) -> list[dict]:
        body = {
            "query": {
                "bool": {
                    "must": [{"match": {"value": keyword}}],
                    "filter": [{"terms": {"resource_key": resource_keys}}],
                }
            },
            "min_score": VALUE_SCORE_THRESHOLD,
            "size": limit,
        }
        result = self._es.search(index=VALUE_INDEX, body=body)
        return result["hits"]["hits"]

    # -- 融合排名 -----------------------------------------------------------

    @staticmethod
    def _add_score(scores: dict[Any, float], key: Any, rank: int) -> None:
        scores[key] = scores.get(key, 0.0) + 1 / (RRF_K + rank)

    @staticmethod
    def _rank(scores: dict[Any, float], limit: int) -> tuple[list[tuple[Any, float]], bool]:
        if not scores:
            return [], False
        ordered = sorted(scores.items(), key=lambda item: (-item[1], str(item[0])))
        max_score = ordered[0][1]
        ranked = [(key, round(score / max_score, 6)) for key, score in ordered[:limit]]
        return ranked, len(ordered) > limit

    # -- 对外入口 -----------------------------------------------------------

    def recall(
        self,
        terms: list[str],
        resource_types: list[str],
        limit_per_type: int = 5,
    ) -> dict[str, Any]:
        """执行召回，返回与 SemanticResourceRecallResponse 同构的字典。"""
        search_limit = limit_per_type * INDEX_SEARCH_LIMIT_MULTIPLIER
        column_keys = sorted(self._catalog.column_keys())
        column_resource_keys = [column_resource_key(t, c) for t, c in column_keys]
        metric_resource_keys = sorted(self._catalog.metric_names())

        failures: list[dict[str, Any]] = []
        warnings: list[str] = []
        column_scores: dict[ColumnKey, float] = {}
        metric_scores: dict[str, float] = {}
        value_scores: dict[tuple[str, str, str], float] = {}

        embeddings: list[list[float]] | None = None
        need_vector = ("column" in resource_types or "metric" in resource_types) and (
            self._embedder.enabled
        )
        if need_vector:
            try:
                embeddings = self._embedder.embed(terms)
            except Exception as exc:  # noqa: BLE001
                logger.warning("向量生成失败，降级为全文召回: %s", exc)
                failures.append(
                    {"resource_type": "column", "channel": "vector", "term": None}
                )

        # 字段与指标：全文 + 向量双通道，通道内按 term 去重后累加 RRF 分数
        for resource_type, index, keys, scores in (
            ("column", COLUMN_INDEX, column_resource_keys, column_scores),
            ("metric", METRIC_INDEX, metric_resource_keys, metric_scores),
        ):
            if resource_type not in resource_types:
                continue
            for channel in ("fulltext", "vector"):
                if channel == "vector" and embeddings is None:
                    continue
                for i, term in enumerate(terms):
                    try:
                        if channel == "fulltext":
                            hits = self._search_text(index, term, keys, search_limit)
                        else:
                            hits = self._search_vector(
                                index, embeddings[i], keys, search_limit
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("检索失败 %s/%s/%s: %s", resource_type, channel, term, exc)
                        failures.append(
                            {"resource_type": resource_type, "channel": channel, "term": term}
                        )
                        continue
                    seen: set[Any] = set()
                    for rank, hit in enumerate(hits, start=1):
                        payload = hit["_source"]["payload"]
                        key = (
                            (payload["t_name"], payload["name"])
                            if resource_type == "column"
                            else payload["name"]
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        self._add_score(scores, key, rank)

        # 字段值：只走全文，按 term 累加
        if "value" in resource_types:
            for term in terms:
                try:
                    hits = self._search_value(term, column_resource_keys, search_limit)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("字段值检索失败 %s: %s", term, exc)
                    failures.append(
                        {"resource_type": "value", "channel": "fulltext", "term": term}
                    )
                    continue
                for rank, hit in enumerate(hits, start=1):
                    source = hit["_source"]
                    column_info = self._catalog.columns.get(
                        (source["t_name"], source["c_name"])
                    )
                    if column_info is None or not column_info.index_values:
                        continue
                    self._add_score(
                        value_scores,
                        (source["t_name"], source["c_name"], source["value"]),
                        rank,
                    )

        ranked_columns, columns_truncated = self._rank(column_scores, limit_per_type)
        ranked_metrics, metrics_truncated = self._rank(metric_scores, limit_per_type)
        ranked_values, values_truncated = self._rank(value_scores, limit_per_type)

        columns, tables, context_truncated = self._build_column_context(
            ranked_columns, ranked_metrics, ranked_values, warnings
        )

        return {
            "status": "partial" if failures else "success",
            "terms": terms,
            "metrics": [
                {
                    "name": self._catalog.metrics[name].name,
                    "description": self._catalog.metrics[name].description,
                    "alias": self._catalog.metrics[name].alias,
                    "relevant_columns": self._catalog.metrics[name].relevant_columns,
                    "rank_score": score,
                }
                for name, score in ranked_metrics
            ],
            "columns": columns,
            "values": [
                {
                    "value": value,
                    "t_name": t_name,
                    "c_name": c_name,
                    "rank_score": score,
                }
                for (t_name, c_name, value), score in ranked_values
            ],
            "tables": tables,
            "failures": failures,
            "warnings": warnings,
            "truncated": bool(
                columns_truncated
                or metrics_truncated
                or values_truncated
                or context_truncated
            ),
        }

    # -- 字段上下文构建 -----------------------------------------------------

    def _build_column_context(
        self,
        ranked_columns: list[tuple[ColumnKey, float]],
        ranked_metrics: list[tuple[str, float]],
        ranked_values: list[tuple[tuple[str, str, str], float]],
        warnings: list[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        contexts: dict[ColumnKey, dict[str, Any]] = {}
        ranked_count = 0
        truncated = False

        def add_column(key: ColumnKey, reason: str, rank_score: float | None = None) -> None:
            nonlocal ranked_count, truncated
            info = self._catalog.columns.get(key)
            if info is None:
                return
            existing = contexts.get(key)
            if existing is not None:
                if reason not in existing["inclusion_reasons"]:
                    existing["inclusion_reasons"].append(reason)
                return
            if reason in _LIMITED_REASONS and ranked_count >= MAX_RANKED_CONTEXT_COLUMNS:
                truncated = True
                return
            contexts[key] = {
                "info": info,
                "inclusion_reasons": [reason],
                "rank_score": rank_score,
            }
            if reason in _LIMITED_REASONS:
                ranked_count += 1

        for key, score in ranked_columns:
            add_column(key, DIRECT_MATCH, score)
        for metric_name, _ in ranked_metrics:
            for ref in self._catalog.metrics[metric_name].relevant_columns:
                add_column((ref["t_name"], ref["c_name"]), METRIC_DEPENDENCY)
        for (t_name, c_name, _), _ in ranked_values:
            add_column((t_name, c_name), VALUE_OWNER)

        participating = {t_name for t_name, _ in contexts}

        # 外键及其直接引用目标，不递归展开
        for column_info in sorted(
            (c for c in self._catalog.columns.values() if c.t_name in participating),
            key=lambda c: (c.t_name, c.name),
        ):
            if not column_info.reference_t_name or not column_info.reference_c_name:
                continue
            add_column((column_info.t_name, column_info.name), FOREIGN_KEY)
            add_column(
                (column_info.reference_t_name, column_info.reference_c_name),
                REFERENCE_TARGET,
            )

        for t_name in sorted({t_name for t_name, _ in contexts}):
            table_info = self._catalog.tables.get(t_name)
            if table_info is None:
                continue
            for pk in table_info.primary_key_columns:
                add_column((t_name, pk), PRIMARY_KEY)

        if truncated:
            warnings.append(
                f"排序后的字段上下文已截断，最多保留 {MAX_RANKED_CONTEXT_COLUMNS} 个资源"
            )

        columns = [
            {
                "t_name": ctx["info"].t_name,
                "name": ctx["info"].name,
                "type": ctx["info"].type,
                "description": ctx["info"].description,
                "alias": ctx["info"].alias,
                "examples": ctx["info"].examples[:COLUMN_EXAMPLE_LIMIT],
                "reference_t_name": ctx["info"].reference_t_name,
                "reference_c_name": ctx["info"].reference_c_name,
                "inclusion_reasons": ctx["inclusion_reasons"],
                "rank_score": ctx["rank_score"],
            }
            for ctx in contexts.values()
        ]

        tables = [
            {
                "name": table.name,
                "role": table.role,
                "description": table.description,
                "primary_key_columns": table.primary_key_columns,
            }
            for t_name in sorted({t_name for t_name, _ in contexts})
            if (table := self._catalog.tables.get(t_name)) is not None
        ]

        return columns, tables, truncated
