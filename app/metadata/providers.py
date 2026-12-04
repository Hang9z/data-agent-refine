"""元数据应用服务组装。"""

from elasticsearch import AsyncElasticsearch

from app.metadata.repositories.column_index import ColumnESRepo
from app.metadata.repositories.metric_index import MetricESRepo
from app.metadata.repositories.postgres import MetaPGRepo
from app.metadata.repositories.source_doris import SourceDorisRepo
from app.metadata.repositories.value_index import ValueESRepo
from app.metadata.services.index import MetaIndexService
from app.metadata.services.search import SemanticCatalog, SemanticResourceRecallService
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager


def build_meta_index_service(
    meta_repo: MetaPGRepo,
    source_repo: SourceDorisRepo,
    es_client: AsyncElasticsearch,
    embedding_client: EmbeddingClient,
) -> MetaIndexService:
    """创建元数据索引同步服务，三个 ES 仓储共用同一个客户端连接池。"""
    return MetaIndexService(
        meta_repo=meta_repo,
        source_repo=source_repo,
        column_repo=ColumnESRepo(client=es_client),
        metric_repo=MetricESRepo(client=es_client),
        embedding_client=embedding_client,
        value_repo=ValueESRepo(client=es_client),
    )

"""
recall 流程1.2: 装配所有数据库工具和全量数据
{
  "tables": {
    "dim_channel_info": {
      "name": "dim_channel_info",
      "role": "dim",
      "primary_key_columns": ["channel_id"],
      "description": "渠道维度表",
      "value_index_cursor_column": "dw_update_time"
    },
    "dwd_trade_order_detail_di": {
      "name": "dwd_trade_order_detail_di",
      "role": "fact",
      "primary_key_columns": ["order_id"],
      "description": "订单明细事实表",
      "value_index_cursor_column": null
    }
  },
  "columns": {
    "('dim_channel_info', 'channel_id')": {
      "t_name": "dim_channel_info", "name": "channel_id", "type": "int(11)",
      "description": "渠道ID", "examples": [1, 2], "alias": [], "index_values": false,
      "reference_t_name": null, "reference_c_name": null
    },
    "('dim_channel_info', 'channel_name')": {
      "t_name": "dim_channel_info", "name": "channel_name", "type": "varchar(64)",
      "description": "渠道名称", "examples": ["微信小程序", "移动应用"], "alias": ["渠道"], "index_values": true,
      "reference_t_name": null, "reference_c_name": null
    },
  },
  "metrics": {
    "下单GMV": {
      "name": "下单GMV",
      "description": "有效订单金额汇总，公式 SUM(sale_amount)",
      "alias": ["GMV", "下单金额"],
      "relevant_columns": [
        {"t_name": "dwd_trade_order_detail_di", "c_name": "sale_amount"}
      ]
    }
  }
}
"""
async def build_semantic_resource_recall_service(
    postgres: PostgresClientManager,
    es_client: AsyncElasticsearch,
    embedding_client: EmbeddingClient,
) -> SemanticResourceRecallService:
    """先读取完整目录并关闭会话，再构建不依赖数据库事务的检索服务。"""
    async with postgres.session() as session:
        repo = MetaPGRepo(session)
        tables = await repo.list_table_infos()
        columns = await repo.list_column_infos()
        metrics = await repo.list_metric_infos()
    return SemanticResourceRecallService(
        embedding_client=embedding_client,
        column_repo=ColumnESRepo(es_client),
        metric_repo=MetricESRepo(es_client),
        value_repo=ValueESRepo(es_client),
        catalog=SemanticCatalog(
            tables={item.name: item for item in tables},
            columns={(item.t_name, item.name): item for item in columns},
            metrics={item.name: item for item in metrics},
        ),
    )
