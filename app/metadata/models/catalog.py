"""元数据目录模型。

用途：维护 Doris 数据仓库的业务语义元数据，给 Agent 生成 SQL 提供表、字段、指标、
关联关系、样例值、取值索引等信息。
表结构：
  table_info      表元数据
  column_info     字段元数据
  metric_info     业务指标元数据（GMV、下单量这类）
  column_metric   字段 <-> 指标多对多关联中间表
内存模型：
  ValueInfo       纯内存实体，不入库，用于往 ES 写入字段取值索引
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypedDict

from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.database.base import MetaBase


class ColumnReference(TypedDict):
    """字段引用结构：唯一标识一个字段，用【表名+字段名】二元组定位。"""

    t_name: str
    c_name: str


type ColumnKey = tuple[str, str]

COLUMN_EXAMPLE_LIMIT = 10


def column_reference_key(reference: ColumnReference) -> ColumnKey:
    """将字典格式的字段引用转为内存可用的元组联合键。"""
    return reference["t_name"], reference["c_name"]


def column_key_reference(key: ColumnKey) -> ColumnReference:
    """将内存元组联合键转回可序列化的字典结构。"""
    return ColumnReference(t_name=key[0], c_name=key[1])


def column_resource_key(t_name: str, c_name: str) -> str:
    """生成稳定无歧义的字符串唯一标识，用于 ES 索引、缓存 key。"""
    return json.dumps(
        [t_name, c_name],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def serialize_column_examples(examples: list[Any]) -> list[Any]:
    """字段样例值序列化：Doris 查回的 Python 原生值 -> 可存 JSON 的稳定形态。"""
    serialized: list[Any] = []
    for value in examples:
        if isinstance(value, (datetime, date)):
            serialized.append(value.isoformat())
        elif isinstance(value, Decimal):
            serialized.append(float(value))
        else:
            serialized.append(value)
    return sorted(serialized, key=str)


class TableInfo(MetaBase):
    """表元数据：记录 Doris 表基础信息、表角色、逻辑主键、增量游标配置。"""

    __tablename__ = "table_info"

    name: Mapped[str] = mapped_column(
        String(256), primary_key=True, comment="表名称，和Doris表名完全一致"
    )
    role: Mapped[str] = mapped_column(
        String(256), nullable=False, comment="表角色：fact事实表 / dim维度表"
    )
    primary_key_columns: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        comment="逻辑主键字段列表，读取Doris UNIQUE KEY，支持多字段联合主键",
    )
    description: Mapped[str] = mapped_column(
        Text, nullable=False, comment="业务含义描述，人工维护的语义说明"
    )
    value_index_cursor_column: Mapped[str | None] = mapped_column(
        String(256),
        nullable=True,
        comment="字段取值索引增量游标列。为空=全量同步取值索引；填写字段名=用该字段做增量拉取",
    )


class ColumnInfo(MetaBase):
    """字段元数据：联合主键 t_name + name，记录字段类型、语义、样例与关联关系。"""

    __tablename__ = "column_info"
    __table_args__ = (
        ForeignKeyConstraint(
            ["reference_t_name", "reference_c_name"],
            ["column_info.t_name", "column_info.name"],
            ondelete="SET NULL",
        ),
    )

    t_name: Mapped[str] = mapped_column(
        String(256),
        ForeignKey("table_info.name", ondelete="CASCADE"),
        primary_key=True,
        comment="所属表名称",
    )
    name: Mapped[str] = mapped_column(
        String(256), primary_key=True, comment="字段名称，Doris原始列名"
    )
    type: Mapped[str] = mapped_column(
        String(256),
        nullable=False,
        comment="Doris字段数据类型，如decimal(18,2)、varchar",
    )
    description: Mapped[str] = mapped_column(
        Text, nullable=False, comment="字段业务语义说明，给Agent理解用"
    )
    examples: Mapped[list[Any]] = mapped_column(
        JSON,
        nullable=False,
        comment="字段采样样例值，最多COLUMN_EXAMPLE_LIMIT条，辅助语义理解",
    )
    alias: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        comment="字段别名，同义词，例如sale_amount别名：下单金额、GMV金额",
    )
    index_values: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="是否开启取值索引：开启后同步该字段的distinct值到ES，用于语义检索",
    )
    reference_t_name: Mapped[str | None] = mapped_column(
        String(256), comment="关联维度表名称（外键对应的表）"
    )
    reference_c_name: Mapped[str | None] = mapped_column(
        String(256), comment="关联维度字段名称（外键对应的字段）"
    )
    value_index_cursor_value: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="取值索引增量水位：上次同步成功的游标值，用来下一次增量拉取新数据",
    )


class MetricInfo(MetaBase):
    """业务指标元数据，relevant_columns 由仓储查询 column_metric 后批量填充。"""

    __tablename__ = "metric_info"
    __allow_unmapped__ = True

    name: Mapped[str] = mapped_column(
        String(256), primary_key=True, comment="指标唯一名称，如：下单GMV"
    )
    description: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="指标口径说明：计算逻辑、过滤条件、统计范围、是否剔除退款等",
    )
    alias: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        comment="指标别名，用户口语提问同义词，例如GMV、交易额",
    )
    relevant_columns: list[ColumnReference]

    def __init__(
        self,
        *,
        name: str,
        description: str,
        alias: list[str],
        relevant_columns: list[ColumnReference] | None = None,
    ) -> None:
        """初始化指标，relevant_columns 为运行时组装的非入库字段。"""
        self.name = name
        self.description = description
        self.alias = alias
        self.relevant_columns = relevant_columns or []


class ColumnMetric(MetaBase):
    """字段与指标的多对多中间表。"""

    __tablename__ = "column_metric"
    __table_args__ = (
        ForeignKeyConstraint(
            ["t_name", "c_name"],
            ["column_info.t_name", "column_info.name"],
            ondelete="CASCADE",
        ),
    )

    t_name: Mapped[str] = mapped_column(
        String(256), primary_key=True, comment="关联字段所在表名"
    )
    c_name: Mapped[str] = mapped_column(
        String(256), primary_key=True, comment="关联字段名称"
    )
    metric_name: Mapped[str] = mapped_column(
        String(256),
        ForeignKey("metric_info.name", ondelete="CASCADE"),
        primary_key=True,
        comment="指标名称",
    )


@dataclass
class ValueInfo:
    """纯内存数据载体，不入库，用于往 ES 写入字段取值索引。"""

    value: str
    t_name: str
    c_name: str
