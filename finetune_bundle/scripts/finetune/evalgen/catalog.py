"""从 PostgreSQL 元数据库加载语义目录。

加载结果与 app/metadata/services/search.py 中的 SemanticCatalog 等价，
供召回复刻和题目校验使用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import psycopg2

from .config import MetaDbConfig

ColumnKey = tuple[str, str]


def column_resource_key(t_name: str, c_name: str) -> str:
    """生成与项目一致的字段唯一标识，用于 ES resource_key 过滤。"""
    return json.dumps([t_name, c_name], ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class TableInfo:
    name: str
    role: str
    description: str
    primary_key_columns: list[str]


@dataclass(frozen=True)
class ColumnInfo:
    t_name: str
    name: str
    type: str
    description: str
    alias: list[str]
    examples: list[Any]
    index_values: bool
    reference_t_name: str | None
    reference_c_name: str | None


@dataclass(frozen=True)
class MetricInfo:
    name: str
    description: str
    alias: list[str]
    relevant_columns: list[dict[str, str]] = field(default_factory=list)


@dataclass
class Catalog:
    tables: dict[str, TableInfo]
    columns: dict[ColumnKey, ColumnInfo]
    metrics: dict[str, MetricInfo]

    def column_keys(self) -> frozenset[ColumnKey]:
        return frozenset(self.columns)

    def metric_names(self) -> frozenset[str]:
        return frozenset(self.metrics)


def _as_list(value: Any) -> list[Any]:
    """PostgreSQL 的 json 列可能被驱动返回 str 或已解析对象，统一成 list。"""
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value)
    return list(value) if isinstance(value, list) else []


def load_catalog(cfg: MetaDbConfig) -> Catalog:
    """读取 table_info / column_info / metric_info / column_metric。"""
    conn = psycopg2.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        dbname=cfg.database,
        connect_timeout=15,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, role, COALESCE(description, ''), primary_key_columns "
                "FROM table_info ORDER BY name"
            )
            tables = {
                row[0]: TableInfo(
                    name=row[0],
                    role=row[1],
                    description=row[2],
                    primary_key_columns=_as_list(row[3]),
                )
                for row in cur.fetchall()
            }

            cur.execute(
                "SELECT t_name, name, type, COALESCE(description, ''), alias, examples, "
                "       index_values, reference_t_name, reference_c_name "
                "FROM column_info ORDER BY t_name, name"
            )
            columns = {
                (row[0], row[1]): ColumnInfo(
                    t_name=row[0],
                    name=row[1],
                    type=row[2],
                    description=row[3],
                    alias=_as_list(row[4]),
                    examples=_as_list(row[5]),
                    index_values=bool(row[6]),
                    reference_t_name=row[7],
                    reference_c_name=row[8],
                )
                for row in cur.fetchall()
            }

            cur.execute(
                "SELECT name, COALESCE(description, ''), alias FROM metric_info ORDER BY name"
            )
            metrics = {
                row[0]: MetricInfo(
                    name=row[0],
                    description=row[1],
                    alias=_as_list(row[2]),
                )
                for row in cur.fetchall()
            }

            cur.execute(
                "SELECT metric_name, t_name, c_name FROM column_metric "
                "ORDER BY metric_name, t_name, c_name"
            )
            for metric_name, t_name, c_name in cur.fetchall():
                metric = metrics.get(metric_name)
                if metric is None:
                    continue
                metric.relevant_columns.append({"t_name": t_name, "c_name": c_name})
    finally:
        conn.close()

    return Catalog(tables=tables, columns=columns, metrics=metrics)
