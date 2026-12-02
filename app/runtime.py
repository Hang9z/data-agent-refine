"""Web 进程资源所有权与启动装配；每次 lifespan 创建独立实例。"""

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI
from loguru import logger

from app.metadata.services.recall_handler import SemanticRecallHandler
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import AuthBase, MetaBase


@dataclass(frozen=True, slots=True)
class WebResources:
    """仅供启动入口和 HTTP 依赖组装使用，不传入业务服务。"""

    auth: PostgresClientManager
    meta: PostgresClientManager
    embedding: EmbeddingClient
    es: AsyncElasticsearch
    recall: SemanticRecallHandler


def _create_resources(stack: AsyncExitStack) -> WebResources:
    """构造资源后立即注册清理，联网初始化由 lifespan 执行。"""
    auth = PostgresClientManager(cfg.auth_postgresql, AuthBase)
    stack.push_async_callback(auth.close)
    meta = PostgresClientManager(cfg.meta_postgresql, MetaBase)
    stack.push_async_callback(meta.close)
    embedding = EmbeddingClient(cfg.embedding)
    stack.push_async_callback(embedding.close)
    es = AsyncElasticsearch(
        hosts=[f"http://{cfg.elasticsearch.host}:{cfg.elasticsearch.port}"]
    )
    stack.push_async_callback(es.close)
    recall = SemanticRecallHandler(meta, embedding, es)
    return WebResources(auth=auth, meta=meta, embedding=embedding, es=es, recall=recall)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时创建资源，失败及退出时逆序清理，避免应用实例之间共享连接。"""
    async with AsyncExitStack() as stack:
        resources = _create_resources(stack)
        logger.info("开始初始化应用资源")
        await resources.auth.init_tables()
        await resources.meta.init_tables()
        logger.info("应用资源初始化完成")
        app.state.resources = resources
        try:
            yield
        finally:
            del app.state.resources
