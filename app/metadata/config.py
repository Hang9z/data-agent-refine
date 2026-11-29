"""元数据导入配置模型。

用于校验 meta_config.yaml 整体结构，导入时由 MetaConfig.model_validate 加载解析；
开启 extra="forbid"，YAML 出现未定义键直接报错，防止配置写错静默忽略。
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

MetadataName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]
MetadataDescription = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
MetadataAlias = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]


class MetaConfigModel(BaseModel):
    """元数据配置模型基类，禁止未定义字段静默忽略。"""

    model_config = ConfigDict(extra="forbid")


class ColumnReferenceConfig(MetaConfigModel):
    """字段引用配置。"""

    t_name: MetadataName
    c_name: MetadataName


class ColumnConfig(MetaConfigModel):
    """字段元数据配置，对应一张表下面的单个字段。"""

    name: MetadataName
    description: MetadataDescription
    alias: list[MetadataAlias] = Field(default_factory=list, max_length=100)
    index_values: bool
    reference_t_name: MetadataName | None = None
    reference_c_name: MetadataName | None = None

    @model_validator(mode="after")
    def validate_reference(self) -> "ColumnConfig":
        """校验外键成对规则：引用表名和引用字段名必须同时填写或同时为空。"""
        if (self.reference_t_name is None) != (self.reference_c_name is None):
            raise ValueError("引用表名和引用字段名必须同时提供")
        return self


class TableConfig(MetaConfigModel):
    """表元数据配置，对应 Doris 里的一张业务表。"""

    name: MetadataName
    role: Literal["fact", "dim"]
    description: MetadataDescription
    value_index_cursor_column: MetadataName | None = None
    columns: list[ColumnConfig] = Field(default_factory=list)


class MetricConfig(MetaConfigModel):
    """指标元数据配置，对应业务指标及关联字段。"""

    name: MetadataName
    description: MetadataDescription
    relevant_columns: list[ColumnReferenceConfig] = Field(
        default_factory=list,
        max_length=100,
    )
    alias: list[MetadataAlias] = Field(default_factory=list, max_length=100)


class MetaConfig(MetaConfigModel):
    """YAML 根节点总配置。"""

    tables: list[TableConfig] = Field(default_factory=list)
    metrics: list[MetricConfig] = Field(default_factory=list)
