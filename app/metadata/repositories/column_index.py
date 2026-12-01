"""字段语义索引访问。"""

from typing import Any

from app.metadata.models.catalog import ColumnInfo, ColumnKey, column_resource_key
from app.metadata.repositories.semantic_index import SemanticIndexRepo


class ColumnESRepo(SemanticIndexRepo[ColumnInfo, ColumnKey]):
    """字段全文与向量索引存储。"""

    _index_name = "data-agent-column"
    _payload_type = ColumnInfo

    @staticmethod
    def _resource_filter(catalog_keys: frozenset[ColumnKey]) -> dict[str, Any]:
        """把 (表, 字段) 坐标集合转成 terms 白名单 DSL。"""
        return {
            "terms": {
                "resource_key": [
                    column_resource_key(t_name, c_name)
                    for t_name, c_name in sorted(catalog_keys)
                ]
            }
        }
