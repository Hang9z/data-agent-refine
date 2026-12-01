"""字段取值索引访问。"""

import json
import uuid
from typing import Any, ClassVar, cast

from elasticsearch import AsyncElasticsearch

from app.metadata.models.catalog import ColumnKey, ValueInfo, column_resource_key
from app.metadata.models.search import SearchHit


def _value_document_id(value_info: ValueInfo) -> str:
    """由 (表, 字段, 取值) 算出稳定文档 id，重复同步覆盖同一条文档。"""
    identity = json.dumps(
        ["value", value_info.t_name, value_info.c_name, value_info.value],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


class ValueESRepo:
    """字段取值索引存储。"""

    _index_name = "data-agent-value"
    _index_mappings: ClassVar[dict[str, Any]] = {
        "dynamic": False,
        "properties": {
            "resource_key": {"type": "keyword"},
            "value": {
                "type": "text",
                "analyzer": "ik_max_word",
                "search_analyzer": "ik_max_word",
            },
            "t_name": {"type": "keyword"},
            "c_name": {"type": "keyword"},
        },
    }

    def __init__(self, client: AsyncElasticsearch) -> None:
        """保存 ES 异步客户端。"""
        self._client = client

    async def reset_index(self) -> None:
        """删掉整份取值索引再按映射重建，全量导入前清场。"""
        await self._client.options(ignore_status=404).indices.delete(
            index=self._index_name
        )
        await self._client.indices.create(
            index=self._index_name, mappings=self._index_mappings
        )

    async def ensure_index(self) -> None:
        """索引不存在才创建，增量同步用，绝不动已有数据。"""
        if not await self._client.indices.exists(index=self._index_name):
            await self._client.indices.create(
                index=self._index_name, mappings=self._index_mappings
            )

    async def upsert(
        self,
        value_infos: list[ValueInfo],
        batch_size: int = 500,
    ) -> None:
        """按稳定 id 分批写入取值文档，存在则覆盖、不存在则新增。"""
        for i in range(0, len(value_infos), batch_size):
            batch = value_infos[i : i + batch_size]
            operations: list[dict[str, Any]] = []
            for value_info in batch:
                operations.append(
                    {
                        "index": {
                            "_index": self._index_name,
                            "_id": _value_document_id(value_info),
                        }
                    }
                )
                operations.append(
                    {
                        "value": value_info.value,
                        "t_name": value_info.t_name,
                        "c_name": value_info.c_name,
                        "resource_key": column_resource_key(
                            value_info.t_name,
                            value_info.c_name,
                        ),
                    }
                )
            result = await self._client.bulk(operations=operations, refresh=False)
            payload = cast(dict[str, Any], result.body)
            if payload.get("errors"):
                raise RuntimeError("Elasticsearch 批量写入存在失败项")

    async def refresh(self) -> None:
        """把写入缓冲区刷成可检索分段，让刚写的取值立刻能搜到。"""
        await self._client.indices.refresh(index=self._index_name)

    async def search_hits(
        self,
        keyword: str,
        *,
        catalog_columns: frozenset[ColumnKey] | None,
        score_threshold: float = 0.6,
        limit: int = 5,
    ) -> list[SearchHit[ValueInfo]]:
        """在白名单字段范围内按关键词字面匹配取值，返回命中项和分数。"""
        if catalog_columns is not None and not catalog_columns:
            return []

        query: dict[str, Any] = {"match": {"value": keyword}}
        if catalog_columns is not None:
            query = {
                "bool": {
                    "must": [query],
                    "filter": [
                        {
                            "terms": {
                                "resource_key": [
                                    column_resource_key(t_name, c_name)
                                    for t_name, c_name in sorted(catalog_columns)
                                ]
                            }
                        }
                    ],
                }
            }

        result = await self._client.search(
            index=self._index_name,
            query=query,
            min_score=score_threshold,
            size=limit,
        )
        payload = cast(dict[str, Any], result.body)
        return [
            SearchHit(
                item=ValueInfo(
                    value=hit["_source"]["value"],
                    t_name=hit["_source"]["t_name"],
                    c_name=hit["_source"]["c_name"],
                ),
                score=float(hit.get("_score") or 0.0),
            )
            for hit in payload["hits"]["hits"]
        ]
