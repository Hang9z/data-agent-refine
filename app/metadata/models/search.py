"""语义索引的数据模型：索引文档、检索命中项、召回请求与响应。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.metadata.models.catalog import ColumnReference

SemanticResourceType = Literal["column", "metric", "value"]
SemanticTextType = Literal["name", "description", "alias"]
ValueIndexSyncMode = Literal["full", "incremental"]


class InclusionReason(StrEnum):
    """字段进入召回上下文的六种引入原因。"""

    DIRECT_MATCH = "direct_match"
    METRIC_DEPENDENCY = "metric_dependency"
    VALUE_OWNER = "value_owner"
    FOREIGN_KEY = "foreign_key"
    REFERENCE_TARGET = "reference_target"
    PRIMARY_KEY = "primary_key"

    @property
    def counts_toward_limit(self) -> bool:
        """30 个名额只计入直接命中与指标依赖两类核心字段。"""
        return self in (InclusionReason.DIRECT_MATCH, InclusionReason.METRIC_DEPENDENCY)


@dataclass(frozen=True, slots=True)
class SemanticIndexDocument:
    """待写入 ES 语义索引的单条文档，一个资源按文本段拆成多条文档。"""

    id: str
    resource_key: str
    text: str
    text_type: SemanticTextType
    embedding: list[float]
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SearchHit[SearchItemT]:
    """检索命中的通用包装对象：把还原后的业务对象和 ES 打分包在一起。"""

    item: SearchItemT
    score: float


class SemanticResourceRecallRequest(BaseModel):
    """Agent 发起语义检索的入参模型。"""

    terms: list[str] = Field(
        min_length=1,
        max_length=50,
        description="用于检索的业务词或同义词，至少 1 个且最多 50 个",
    )
    resource_types: list[SemanticResourceType] = Field(
        min_length=1,
        max_length=3,
        description="需要检索的字段、指标或字段值资源类型，可多选",
    )
    limit_per_type: int = Field(
        default=5, ge=1, le=20, description="每类候选的最大数量，范围 1 到 20"
    )

    @field_validator("terms")
    @classmethod
    def normalize_string_list(cls, values: list[str]) -> list[str]:
        """去除首尾空白、过滤空字符串并保序去重。"""
        normalized = list(
            dict.fromkeys(value.strip() for value in values if value.strip())
        )
        if not normalized:
            raise ValueError("terms 至少需要一个非空检索词")
        return normalized

    @field_validator("resource_types")
    @classmethod
    def deduplicate_resource_types(
        cls, values: list[SemanticResourceType]
    ) -> list[SemanticResourceType]:
        """对传入的资源类型保序去重。"""
        return list(dict.fromkeys(values))


class SemanticColumnRecallResult(BaseModel):
    """召回结果-字段。"""

    t_name: str
    name: str
    type: str
    description: str
    alias: list[str]
    examples: list[Any]
    reference_t_name: str | None
    reference_c_name: str | None
    inclusion_reasons: list[str]
    rank_score: float | None


class SemanticMetricRecallResult(BaseModel):
    """召回结果-指标。"""

    name: str
    description: str
    alias: list[str]
    relevant_columns: list[ColumnReference]
    rank_score: float


class SemanticValueRecallResult(BaseModel):
    """召回结果-枚举取值。"""

    value: str
    t_name: str
    c_name: str
    rank_score: float


class SemanticTableContext(BaseModel):
    """命中字段所属表的附加信息。"""

    name: str
    role: str
    description: str
    primary_key_columns: list[str]


class SemanticRecallFailure(BaseModel):
    """单条检索通道失败记录。"""

    model_config = ConfigDict(frozen=True)

    resource_type: SemanticResourceType
    channel: Literal["fulltext", "vector"]
    term: str | None


class SemanticResourceRecallResponse(BaseModel):
    """召回接口最终返回给 Agent 的完整响应体。"""

    status: Literal["success", "partial"]
    terms: list[str]
    metrics: list[SemanticMetricRecallResult]
    columns: list[SemanticColumnRecallResult]
    values: list[SemanticValueRecallResult]
    tables: list[SemanticTableContext]
    failures: list[SemanticRecallFailure]
    warnings: list[str]
    truncated: bool
