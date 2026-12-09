"""Web 进程资源所有权与启动装配；每次 lifespan 创建独立实例。"""

from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from elasticsearch import AsyncElasticsearch
from fastapi import FastAPI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from loguru import logger
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from app.assistant.agents.manager import AgentManager
from app.assistant.repositories.conversation import conversation_repository
from app.assistant.services.conversation import ConversationLifecycleService
from app.assistant.services.run import ConversationRunService
from app.assistant.services.tasks import ConversationTasks
from app.metadata.services.recall_handler import SemanticRecallHandler
from app.query.services.execution_handler import QueryExecutionHandler
from app.sandbox import DockerSandboxManager
from app.shared.clients.doris_client_manager import (
    DorisQueryClientRegistry,
)
from app.shared.clients.embedding_client_manager import EmbeddingClient
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import AssistantBase, AuthBase, MetaBase


@dataclass(frozen=True, slots=True)
class WebResources:
    """仅供启动入口和 HTTP 依赖组装使用，不传入业务服务。"""

    auth: PostgresClientManager
    meta: PostgresClientManager
    assistant: PostgresClientManager
    query_clients: DorisQueryClientRegistry
    embedding: EmbeddingClient
    es: AsyncElasticsearch
    checkpoint_pool: AsyncConnectionPool[AsyncConnection[DictRow]]
    checkpointer: AsyncPostgresSaver
    sandbox: DockerSandboxManager
    agents: AgentManager
    runs: ConversationRunService
    conversations: ConversationLifecycleService
    recall: SemanticRecallHandler
    tasks: ConversationTasks


def _create_resources(stack: AsyncExitStack) -> WebResources:
    """构造资源后立即注册清理，联网初始化由 lifespan 执行。"""
    # 被谁调：lifespan 开场调用一次——每个 FastAPI 应用实例（每次 lifespan）一份
    # 参数：
    #   stack: AsyncExitStack —— lifespan 建好的退出栈；这里每建一个资源就往里
    #   push 一个 close 回调，退出时后进先出
    # 返回：
    #   WebResources —— 14 项资源打包：三个 PG 管理器、Doris 客户端注册表、
    #   embedding、ES、checkpoint 池与 checkpointer、沙箱管理器、AgentManager、
    #   Run 服务、生命周期服务、召回服务、后台任务服务
    # 怎么做（建一个 → 注册清理 → 下一个）：
    #   1. auth / meta / assistant 三个 PostgresClientManager 逐个 new（各自绑
    #      AuthBase / MetaBase / AssistantBase 元数据），每个立刻 push close
    #   2. Doris 注册表、EmbeddingClient、AsyncElasticsearch 同样处理
    #   3. checkpoint_pool：make_conninfo 拼 LangGraph 库连接串，min_size=1 /
    #      max_size=20 / open=False，kwargs 用 autocommit=True、
    #      prepare_threshold=0、row_factory=dict_row（checkpointer 的硬要求），
    #      建 AsyncPostgresSaver 包住池
    #   4. DockerSandboxManager()——沙箱管理器不挂任何宿主机目录，
    #      技能只走 Agent 文件系统的 backend 路由（11 篇 filesystem）
    #   5. recall → AgentManager（消费 checkpointer/sandbox/recall/query）→
    #      runs → conversations（传 lambda: conversation_repository(assistant)
    #      延迟建仓库）→ tasks，逐个 push close
    #   6. 打包 WebResources 返回
    #   数据流：cfg → 各客户端；recall 只持有 meta/embedding/es；
    #   query_clients 只进 QueryExecutionHandler；WebResources → app.state → 依赖注入
    # 例：退出顺序是 tasks → runs → agents → sandbox → 池 → es → …（后登记的先关）
    auth = PostgresClientManager(cfg.auth_postgresql, AuthBase)
    # 每建一个资源就立刻注册清理：AsyncExitStack 退出时按后进先出关闭，
    # 中途任何一个失败，已建的都会被关掉，不会漏连接
    stack.push_async_callback(auth.close)
    meta = PostgresClientManager(cfg.meta_postgresql, MetaBase)
    stack.push_async_callback(meta.close)
    assistant = PostgresClientManager(cfg.langgraph_postgresql, AssistantBase)
    stack.push_async_callback(assistant.close)
    query_clients = DorisQueryClientRegistry(cfg.doris)
    stack.push_async_callback(query_clients.close)
    embedding = EmbeddingClient(cfg.embedding)
    stack.push_async_callback(embedding.close)
    es = AsyncElasticsearch(
        hosts=[f"http://{cfg.elasticsearch.host}:{cfg.elasticsearch.port}"]
    )
    stack.push_async_callback(es.close)
    db = cfg.langgraph_postgresql
    conninfo = make_conninfo(
        host=db.host,
        port=db.port,
        user=db.user,
        password=db.password.get_secret_value(),
        dbname=db.database,
    )
    checkpoint_pool = AsyncConnectionPool[AsyncConnection[DictRow]](
        conninfo=conninfo,
        min_size=1,
        max_size=20,
        open=False,
        # autocommit + prepare_threshold=0 是 LangGraph checkpointer 的要求：
        # 它自己管事务，并在同一条连接上反复执行同名语句，预处理语句会撞类型
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    stack.push_async_callback(checkpoint_pool.close)
    checkpointer = AsyncPostgresSaver(checkpoint_pool)
    sandbox = DockerSandboxManager()
    stack.push_async_callback(sandbox.close)
    recall = SemanticRecallHandler(meta, embedding, es)
    agents = AgentManager(
        checkpointer,
        sandbox,
        recall,
        QueryExecutionHandler(sandbox, auth, query_clients),
    )
    stack.push_async_callback(agents.close)
    runs = ConversationRunService(agents, sandbox)
    stack.push_async_callback(runs.close)
    conversations = ConversationLifecycleService(
        lambda: conversation_repository(assistant),
        agents,
        sandbox,
        runs,
    )
    tasks = ConversationTasks(assistant, conversations)
    stack.push_async_callback(tasks.close)
    return WebResources(
        auth=auth,
        meta=meta,
        assistant=assistant,
        query_clients=query_clients,
        embedding=embedding,
        es=es,
        checkpoint_pool=checkpoint_pool,
        checkpointer=checkpointer,
        sandbox=sandbox,
        agents=agents,
        runs=runs,
        conversations=conversations,
        recall=recall,
        tasks=tasks,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时创建资源，失败及退出时逆序清理，避免应用实例之间共享连接。"""
    # 被谁调：FastAPI 在启动时调用一次、关闭时收尾一次；uvicorn 的 lifespan 机制触发
    # 参数：
    #   app: FastAPI —— main.py 传入的应用实例；资源最终挂到 app.state.resources
    # 返回：
    #   AsyncIterator[None] —— asynccontextmanager；yield 前是启动段，
    #   yield 期间服务请求，finally（含启动失败）做清理
    # 怎么做（初始化顺序有讲究）：
    #   1. AsyncExitStack + _create_resources：建资源并登记关闭
    #   2. checkpoint_pool.open(wait=True) 先开池——checkpointer.setup 要用
    #   3. checkpointer.setup()（建 LangGraph 表）→ sandbox.init()（拉起容器池）
    #      → agents.init()（建模型客户端）
    #   4. 三个 PG 库 init_tables() 建业务表
    #   5. tasks.start() 最后启动——任务一跑就访问库和沙箱，必须等它们就位；
    #      resources 挂上 app.state 供依赖注入取用
    #   6. yield；finally 里 del app.state.resources，栈退出时逆序关闭
    #   数据流：_create_resources 产出 → 逐项 init → app.state → HTTP 依赖
    # 例：池没开就调 checkpointer.setup() 会直接抛错，所以第 2 步必须在前
    async with AsyncExitStack() as stack:
        resources = _create_resources(stack)
        logger.info("开始初始化应用资源")
        # 顺序有讲究：先开池（checkpointer 的 setup 要用），再建表，再起沙箱和模型，
        # 最后才让 tasks 开始扫——任务一启动就会访问库和沙箱
        await resources.checkpoint_pool.open(wait=True)
        await resources.checkpointer.setup()
        await resources.sandbox.init()
        await resources.agents.init()
        for postgres in (resources.auth, resources.meta, resources.assistant):
            await postgres.init_tables()
        logger.info("应用资源初始化完成")
        resources.tasks.start()
        app.state.resources = resources
        try:
            yield
        finally:
            del app.state.resources
