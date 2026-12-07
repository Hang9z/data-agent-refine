"""多智能体自检：协议、提示词、文件系统、模型工厂、中间件、工具、图装配、标题服务。

不建容器：图装配部分用只带 workspace_dir 的假后端。不发请求：模型客户端真实构造，
但只调 `_get_request_payload`（纯本地组装）。连真 PG 的只有标题服务，且建在临时
schema 里，跑完 DROP SCHEMA CASCADE。
在项目根目录执行：uv run python -m app.assistant.check_agents
"""

from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from deepagents.backends import CompositeBackend
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.assistant.agents import manager as manager_module
from app.assistant.agents.context import (
    PlannerTurnContext,
    SubagentStatusActivity,
    build_planner_config,
    get_thread_id,
)
from app.assistant.agents.filesystem import (
    agent_skills_mount_path,
    build_agent_filesystem,
)
from app.assistant.agents.manager import AgentManager
from app.assistant.agents.middleware.message_context import (
    MessageContextMiddleware,
    _project_messages,
)
from app.assistant.agents.middleware.task_activity import TaskActivityMiddleware
from app.assistant.agents.model_factory import (
    DataAgentDeepSeek,
    create_configured_model,
)
from app.assistant.agents.resources import (
    ASSISTANT_RESOURCES_DIR,
    SYSTEM_PROMPTS,
    TITLE_PROMPT,
)
from app.assistant.agents.tools.execute_sql import create_execute_sql_tool
from app.assistant.agents.tools.semantic_recall import (
    _semantic_recall_payload,
    create_semantic_recall_tool,
)
from app.assistant.agents.tools.shell import create_shell_tool
from app.assistant.models.conversation import Conversation  # noqa: F401  建表要用
from app.assistant.repositories.conversation import conversation_repository
from app.assistant.services import title as title_module
from app.assistant.services.title import ConversationTitleService
from app.metadata.models.search import (
    SemanticColumnRecallResult,
    SemanticMetricRecallResult,
    SemanticResourceRecallResponse,
    SemanticTableContext,
    SemanticValueRecallResult,
)
from app.query.errors import QueryPermissionDeniedError, QueryRejectedError
from app.query.models.validation import QueryValidationResult
from app.sandbox.backend import DockerSandboxBackend
from app.sandbox.paths import SandboxReadonlyMount
from app.shared.config.app_config import cfg
from app.shared.contracts.analysis import AGENT_TYPES
from app.shared.database.base import AssistantBase

CONVERSATION_ID = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
USER_ID = 7
SCHEMA = "chk_03_11"


class FakeSandboxBackend:
    """假沙箱后端：文件系统装配和图构建只读 workspace_dir。"""

    def __init__(self, workspace_dir: str = "/data/conv-1") -> None:
        self.workspace_dir = workspace_dir


def show_protocol() -> None:
    """身份、运行配置、子 Agent 活动事件。"""
    print("\n协议层：")
    print(f"  thread_id = {get_thread_id(USER_ID, CONVERSATION_ID)}")
    config = build_planner_config(USER_ID, CONVERSATION_ID)
    configurable = config.get("configurable", {})
    print(f"  configurable 键 = {', '.join(sorted(configurable))}")
    print(f"  checkpoint_ns = {configurable['checkpoint_ns']!r}（根图）")
    print(f"  conversation_id 是 str = {isinstance(configurable['conversation_id'], str)}")
    turn = PlannerTurnContext(USER_ID, CONVERSATION_ID)
    print(f"  turn 身份 = {turn.user_id} / {turn.conversation_id}")
    try:
        turn.user_id = 8  # type: ignore[misc]
        print("  frozen 不可改 = False")
    except FrozenInstanceError:
        print("  frozen 不可改 = True")
    activity = SubagentStatusActivity("call_1", "analyst", "running")
    print(f"  活动事件字段 = {activity.delegation_id} {activity.agent_type} {activity.status}")
    print(f"  slots 生效（无 __dict__）= {not hasattr(activity, '__dict__')}")


def show_resources() -> None:
    """四份提示词与标题提示词在导入期加载。"""
    print("\n提示词资源：")
    print(f"  SYSTEM_PROMPTS 键 = {sorted(SYSTEM_PROMPTS)}")
    print(f"  覆盖四个角色 = {set(SYSTEM_PROMPTS) == {'planner', *AGENT_TYPES}}")
    rows = {role: len(prompt.splitlines()) for role, prompt in SYSTEM_PROMPTS.items()}
    print(f"  各角色行数 = {rows}")
    print(f"  planner 首行 = {SYSTEM_PROMPTS['planner'].splitlines()[0]}")
    print(f"  reviewer 首行 = {SYSTEM_PROMPTS['reviewer'].splitlines()[0]}")
    print(f"  TITLE_PROMPT 首行 = {TITLE_PROMPT.splitlines()[0]}")
    skills = sorted(
        path.parent.relative_to(ASSISTANT_RESOURCES_DIR).as_posix()
        for path in (ASSISTANT_RESOURCES_DIR / "analyst" / "skills").glob("*/SKILL.md")
    )
    print(f"  analyst 技能 = {skills}")
    has_skills = [
        role
        for role in AGENT_TYPES
        if (ASSISTANT_RESOURCES_DIR / role / "skills").is_dir()
    ]
    print(f"  有技能目录的角色 = {has_skills}")


def show_filesystem() -> None:
    """技能路由、CompositeBackend 分发、只读规则与工具集。"""
    print("\n文件系统装配：")
    print(f"  analyst 技能路由路径 = {agent_skills_mount_path('analyst')}")

    backend = cast(DockerSandboxBackend, FakeSandboxBackend())
    plain = build_agent_filesystem(backend)
    print(f"  默认文件工具 = {[tool.name for tool in plain.tools]}")
    read_only = build_agent_filesystem(backend, tools=["read_file"])
    print(f"  Planner 文件工具 = {[tool.name for tool in read_only.tools]}")

    skill_mount = SandboxReadonlyMount(
        source=ASSISTANT_RESOURCES_DIR / "analyst" / "skills",
        target=PurePosixPath(agent_skills_mount_path("analyst")),
    )
    mounted = build_agent_filesystem(backend, skill_mount=skill_mount)
    composite = cast(CompositeBackend, mounted.backend)
    print(f"  后端类型 = {type(mounted.backend).__name__}")
    print(f"  路由前缀 = {list(composite.routes)}")
    print(f"  artifacts_root = {composite.artifacts_root}")
    permission = mounted._permissions[0]
    print(f"  只读规则 = {permission.operations} {permission.mode} {permission.paths}")
    print(f"  无技能时不带规则 = {build_agent_filesystem(backend)._permissions == []}")


async def show_model_factory() -> None:
    """模型类选择、请求参数、reasoning_content 回传。"""
    print("\n模型工厂：")
    async with create_configured_model(cfg.lm_config.use) as model:
        print(f"  类名 = {type(model).__name__}")
        print(f"  是 DeepSeek 子类 = {isinstance(model, DataAgentDeepSeek)}")
        assert isinstance(model, DataAgentDeepSeek)
        print(f"  max_retries = {model.max_retries}，streaming = {model.streaming}")
        payload = model._get_request_payload(
            [
                HumanMessage("昨天华东的 GMV 为什么掉了"),
                AIMessage(
                    content="先看订单表",
                    additional_kwargs={"reasoning_content": "要按区域拆"},
                ),
            ]
        )
    user_item, ai_item = payload["messages"]
    print(f"  用户消息条目键 = {sorted(user_item)}")
    print(f"  助手消息条目键 = {sorted(ai_item)}")
    print(f"  回传 reasoning_content = {ai_item['reasoning_content']!r}")
    print(f"  用户消息不带该字段 = {'reasoning_content' not in user_item}")


class FakeModelRequest:
    """只有 messages 与 override 的假请求对象。"""

    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages

    def override(self, **kwargs: Any) -> "FakeModelRequest":
        return FakeModelRequest(kwargs.get("messages", self.messages))


async def show_message_context() -> None:
    """用户消息时间只在发给模型的那份上，不改原消息。"""
    print("\n消息时间中间件：")
    now = "2026-04-15T09:30:00+00:00"
    human = HumanMessage(content="昨天华东的 GMV", additional_kwargs={"received_at": now})
    plain = HumanMessage(content="没有时间戳")
    assistant = AIMessage(content="好的", additional_kwargs={"received_at": now})
    projected = _project_messages([human, plain, assistant])
    content_blocks = projected[0].content
    assert isinstance(content_blocks, list)
    first_block = content_blocks[0]
    second_block = content_blocks[1]
    assert isinstance(first_block, dict)
    assert isinstance(second_block, dict)
    print(f"  首块类型 = {first_block['type']}，内容 = {first_block['text']}")
    print(f"  时间块被前置 = {second_block['text']!r}")
    print(f"  原消息未被改 = {isinstance(human.content, str)}")
    print(f"  AIMessage 不投影 = {isinstance(projected[2].content, str)}")
    print(f"  无时间戳不投影 = {isinstance(projected[1].content, str)}")

    middleware = MessageContextMiddleware()
    request = FakeModelRequest([human])

    def sync_handler(item: FakeModelRequest) -> FakeModelRequest:
        return item

    async def async_handler(item: FakeModelRequest) -> FakeModelRequest:
        return item

    sync_out = cast(
        FakeModelRequest, middleware.wrap_model_call(request, sync_handler)  # type: ignore[arg-type]
    )
    async_out = cast(
        FakeModelRequest,
        await middleware.awrap_model_call(request, async_handler),  # type: ignore[arg-type]
    )
    print(f"  同步路径带时间 = {sync_out.messages[0].content[0]['text'][:9]}")
    print(f"  同步异步一致 = {sync_out.messages[0].content == async_out.messages[0].content}")


class FakeStreamWriter:
    """收集写进 custom 流的事件。"""

    def __init__(self) -> None:
        self.events: list[SubagentStatusActivity] = []

    def __call__(self, event: SubagentStatusActivity) -> None:
        self.events.append(event)


class FakeToolRequest:
    """只有 tool_call 与 runtime 的假 ToolCallRequest。"""

    def __init__(
        self,
        name: str,
        call_id: str | None,
        args: dict[str, Any],
        writer: FakeStreamWriter,
    ) -> None:
        self.tool_call = {"name": name, "id": call_id, "args": args}
        self.runtime = SimpleNamespace(stream_writer=writer)


async def show_task_activity() -> None:
    """task 工具的前后事件，含失败与取消两种非正常收尾。"""
    print("\n任务活动中间件：")
    middleware = TaskActivityMiddleware()

    async def run(
        name: str,
        args: dict[str, Any],
        outcome: str,
        call_id: str | None = "call_1",
    ) -> list[tuple[str, str]]:
        writer = FakeStreamWriter()

        async def handler(request: FakeToolRequest) -> ToolMessage | Any:
            if outcome == "raise":
                raise RuntimeError("子 Agent 崩了")
            if outcome == "cancel":
                raise __import__("asyncio").CancelledError
            if outcome == "error":
                return ToolMessage(content="失败", tool_call_id="call_1", status="error")
            return ToolMessage(content="成功", tool_call_id="call_1")

        request = FakeToolRequest(name, call_id, args, writer)
        try:
            await middleware.awrap_tool_call(request, handler)  # type: ignore[arg-type]
        except BaseException:  # noqa: BLE001, S110
            pass
        return [(event.delegation_id, event.status) for event in writer.events]

    print(f"  正常完成 = {await run('task', {'subagent_type': 'analyst'}, 'ok')}")
    print(f"  ToolMessage 报错 = {await run('task', {'subagent_type': 'explorer'}, 'error')}")
    print(f"  抛异常 = {await run('task', {'subagent_type': 'reviewer'}, 'raise')}")
    print(f"  被取消 = {await run('task', {'subagent_type': 'analyst'}, 'cancel')}")
    print(f"  非 task 工具 = {await run('shell', {'subagent_type': 'analyst'}, 'ok')}")
    print(f"  未知角色 = {await run('task', {'subagent_type': 'writer'}, 'ok')}")
    print(f"  没有 call id = {await run('task', {'subagent_type': 'analyst'}, 'ok', None)}")


class ShellResult:
    """假沙箱命令结果。"""

    def __init__(
        self,
        output: str | None = None,
        exit_code: int | None = 0,
        status: str = "completed",
        output_path: str | None = None,
    ) -> None:
        self.output = output
        self.error = None
        self.exit_code = exit_code
        self.status = status
        self.output_path = output_path


class FakeShellBackend:
    """按构造参数返回固定结果的假沙箱。"""

    def __init__(self, result: ShellResult) -> None:
        self._result = result

    async def run_shell(self, command: str) -> ShellResult:
        return self._result


class FakeQueryResult(BaseModel):
    """只提供 model_dump 的假执行结果。"""

    path: str
    columns: list[str]
    row_count: int


class FakeQueryHandler:
    """按 mode 返回成功或抛四种异常之一。"""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls: list[tuple[Any, ...]] = []

    async def execute(
        self,
        user_id: int,
        conversation_id: UUID,
        sql: str,
        *,
        purpose: str,
    ) -> FakeQueryResult:
        self.calls.append((user_id, conversation_id, sql, purpose))
        if self.mode == "denied":
            raise QueryPermissionDeniedError("Access denied for user")
        if self.mode == "rejected":
            raise QueryRejectedError(
                QueryValidationResult(
                    valid=False, normalized_sql=None, issues=["仅允许执行 SELECT 或 WITH 只读查询语句"]
                )
            )
        if self.mode == "error":
            raise RuntimeError("Doris 连接中断")
        return FakeQueryResult(path="/data/conv-1/q.csv", columns=["a"], row_count=1)


class FakeToolRuntime:
    """只有 config 的假 ToolRuntime。"""

    def __init__(self) -> None:
        self.config = {
            "configurable": {
                "user_id": USER_ID,
                "conversation_id": str(CONVERSATION_ID),
            }
        }


class FakeRecallHandler:
    """占位召回处理器：工具测试只验参数 schema。"""

    async def search(self, request: Any) -> Any:
        raise AssertionError("本用例不调用 search")


def _tool_coro(tool: BaseTool) -> Any:
    """取出 StructuredTool 的异步执行协程，供自检脚本直接调用。"""
    assert isinstance(tool, StructuredTool) and tool.coroutine is not None
    return tool.coroutine


async def show_tools() -> None:
    """三个工具：名称、参数 schema、四类返回、召回投影。"""
    print("\n三个工具：")
    shell = create_shell_tool(cast(Any, FakeShellBackend(ShellResult(output="total 3"))))
    print(f"  shell 名称 = {shell.name}，参数 = {sorted(shell.args)}")
    print(f"  正常输出 = {await _tool_coro(shell)('ls')!r}")
    failed = create_shell_tool(
        cast(Any, FakeShellBackend(ShellResult(output="", exit_code=2)))
    )
    print(f"  非零退出码 = {await _tool_coro(failed)('false')!r}")
    timeout = create_shell_tool(
        cast(Any, FakeShellBackend(ShellResult(output=None, exit_code=None, status="timeout")))
    )
    print(f"  未完成 = {await _tool_coro(timeout)('sleep 99')!r}")
    logged = create_shell_tool(
        cast(Any, FakeShellBackend(ShellResult(output="out", output_path="/data/conv-1/.shell/1.log")))
    )
    print(f"  附日志路径 = {await _tool_coro(logged)('make build')!r}")

    ok_handler = FakeQueryHandler("ok")
    success = create_execute_sql_tool(cast(Any, ok_handler))
    print(f"  execute_sql 名称 = {success.name}，参数 = {sorted(success.args)}")
    print(f"  runtime 不进 schema = {'runtime' not in success.args}")
    result = await _tool_coro(success)(FakeToolRuntime(), "SELECT 1", "  验证连通  ")
    print(f"  成功返回 = {sorted(result)}")
    print(f"  产物路径 = {result['path']}")
    print(f"  身份来自 config = {ok_handler.calls[0][:2] == (USER_ID, CONVERSATION_ID)}")
    print(f"  purpose 已去空白 = {ok_handler.calls[0][3]!r}")
    denied = await _tool_coro(
        create_execute_sql_tool(cast(Any, FakeQueryHandler("denied")))
    )(FakeToolRuntime(), "SELECT 1", "越权")
    print(f"  权限不足 code = {denied.get('code')}")
    print(f"  权限不足 hint 首句 = {denied.get('hint', '').split('，')[0]}")
    rejected = await _tool_coro(
        create_execute_sql_tool(cast(Any, FakeQueryHandler("rejected")))
    )(FakeToolRuntime(), "DELETE FROM t", "写操作")
    print(f"  校验拒绝 issues = {rejected['validation']['issues']}")
    broken = await _tool_coro(
        create_execute_sql_tool(cast(Any, FakeQueryHandler("error")))
    )(FakeToolRuntime(), "SELECT 1", "连接")
    print(f"  其他异常 = {broken['details'][0]['type']} / {broken['message']}")

    recall = create_semantic_recall_tool(FakeRecallHandler())  # type: ignore[arg-type]
    print(f"  召回工具名称 = {recall.name}，参数 = {sorted(recall.args)}")

    payload = _semantic_recall_payload(_recall_response())
    table = payload["tables"]["dwd_order"]
    print(f"  召回表 = {list(payload['tables'])}")
    print(f"  表字段 = {sorted(table)}")
    print(f"  表内列 = {sorted(table['columns'])}")
    print(f"  列的取值 = {table['columns']['region']['values']}")
    print(f"  孤立列不建表 = {'dim_shop' not in payload['tables']}")
    print(f"  无主取值被丢弃 = {'status' not in table['columns']}")
    print(f"  指标键 = {list(payload['metrics'])}")
    print(f"  指标字段 = {sorted(payload['metrics']['GMV'])}")


def _recall_response() -> SemanticResourceRecallResponse:
    """构造一份含孤立列、无主取值的召回响应。"""
    column_kwargs: dict[str, Any] = {
        "type": "decimal(18,2)",
        "description": "",
        "alias": [],
        "examples": [],
        "reference_t_name": None,
        "reference_c_name": None,
        "inclusion_reasons": ["name"],
        "rank_score": 0.8,
    }
    return SemanticResourceRecallResponse(
        status="success",
        terms=["GMV"],
        metrics=[
            SemanticMetricRecallResult(
                name="GMV",
                description="成交总额",
                alias=["成交额"],
                relevant_columns=[{"t_name": "dwd_order", "c_name": "amount"}],
                rank_score=0.9,
            )
        ],
        columns=[
            SemanticColumnRecallResult(t_name="dwd_order", name="amount", **column_kwargs),
            SemanticColumnRecallResult(t_name="dwd_order", name="region", **column_kwargs),
            SemanticColumnRecallResult(t_name="dim_shop", name="shop_id", **column_kwargs),
        ],
        values=[
            SemanticValueRecallResult(value="华东", t_name="dwd_order", c_name="region", rank_score=0.5),
            SemanticValueRecallResult(value="已支付", t_name="dwd_order", c_name="status", rank_score=0.4),
        ],
        tables=[
            SemanticTableContext(
                name="dwd_order", role="fact", description="订单明细", primary_key_columns=["order_id"]
            )
        ],
        failures=[],
        warnings=[],
        truncated=False,
    )


class FakeGraph:
    """记录的图构造参数。"""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


_NODE_ALIASES = {
    "PatchToolCallsMiddleware.before_agent": "patch",
    "SkillsMiddleware.before_agent": "skills",
}


def _short_nodes(nodes: Iterable[str]) -> list[str]:
    """把 LangGraph 节点名缩成短别名，避免输出折行。"""
    return sorted(_NODE_ALIASES.get(name, name) for name in nodes)


async def show_manager() -> None:
    """模型去重、四个角色的工具与中间件、真实编译后的节点。"""
    print("\n图装配：")
    manager = AgentManager(None, None, None, None)  # type: ignore[arg-type]
    print(f"  模型名集合 = {sorted(manager._model_names)}")
    print(f"  Planner 模型 = {manager._planner_model_name}")
    follows_default = set(manager._specialist_model_names.values())
    print(f"  三个角色都跟随默认 = {follows_default == {manager._planner_model_name}}")
    await manager.init()
    print(f"  已建模型客户端 = {sorted(manager._models)}")

    recorded: list[FakeGraph] = []
    real_create = manager_module.create_deep_agent

    def fake_create(**kwargs: Any) -> FakeGraph:
        graph = FakeGraph(**kwargs)
        recorded.append(graph)
        return graph

    manager_module.create_deep_agent = fake_create  # type: ignore[assignment]
    try:
        manager._build_planner(USER_ID, CONVERSATION_ID, FakeSandboxBackend())  # type: ignore[arg-type]
    finally:
        manager_module.create_deep_agent = real_create  # type: ignore[assignment]

    for graph in recorded:
        kwargs = graph.kwargs
        if "subagents" in kwargs:
            names = [sub["name"] for sub in kwargs["subagents"]]
            print(f"  {kwargs['name']:<8} 工具 = {[t.name for t in kwargs['tools']]}")
            print(f"  {kwargs['name']:<8} 文件工具 = {[t.name for t in kwargs['middleware'][0].tools]}")
            print(f"  {kwargs['name']:<8} 子 Agent = {names}")
            middleware = [
                type(item).__name__.removesuffix("Middleware")
                for item in kwargs["middleware"]
            ]
            print(f"  {kwargs['name']:<8} 中间件 = {middleware}")
            print(f"  {kwargs['name']:<8} checkpointer = {kwargs['checkpointer']!r}")
        else:
            print(f"  {kwargs['name']:<8} 工具 = {[t.name for t in kwargs['tools']]}")
            print(f"  {kwargs['name']:<8} 文件工具 = {[t.name for t in kwargs['middleware'][0].tools]}")
            print(f"  {kwargs['name']:<8} 技能 = {kwargs.get('skills')}")
            print(f"  {kwargs['name']:<8} 技能路由 = {list(kwargs['backend'].routes)}")
            print(f"  {kwargs['name']:<8} checkpointer = {kwargs['checkpointer']!r}")

    backend = FakeSandboxBackend()
    planner = manager._build_planner(USER_ID, CONVERSATION_ID, backend)  # type: ignore[arg-type]
    print(f"  真实编译类型 = {type(planner).__name__}")
    print(f"  根图节点 = {_short_nodes(planner.get_graph().nodes)}")
    specialists = manager._build_specialists(backend)  # type: ignore[arg-type]
    for sub in specialists:
        nodes = _short_nodes(sub["runnable"].get_graph().nodes)
        print(f"  {sub['name']:<8} 图节点 = {nodes}")
    await manager.close()
    print(f"  关闭后模型数 = {len(manager._models)}")


class FakeTitleModel:
    """假模型：只实现 ainvoke，供标题服务验证清洗与写库。"""

    text = ""
    seen = 0

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        FakeTitleModel.seen = len(messages[1].content)
        return AIMessage(content=FakeTitleModel.text)


@asynccontextmanager
async def _fake_model(model_name: str) -> AsyncGenerator[FakeTitleModel]:
    """替代 create_configured_model 的假上下文。"""
    yield FakeTitleModel()


def _build_pg() -> tuple[Any, Any]:
    """在临时 schema 上建会话表，返回 (engine, 假 PG 管理器)。"""
    endpoint = cfg.auth_postgresql
    engine = create_async_engine(
        URL.create(
            drivername="postgresql+psycopg",
            username=endpoint.user,
            password=endpoint.password.get_secret_value(),
            host=endpoint.host,
            port=endpoint.port,
            database=endpoint.database,
        ),
        connect_args={"options": f"-csearch_path={SCHEMA}"},
    )
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    class _PG:
        """只提供 session() 的假管理器。"""

        session = session_factory

    return engine, _PG()


async def show_title_service() -> None:
    """标题清洗、截断、空标题不写库。"""
    print("\n标题服务（临时 schema）：")
    engine, fake_pg = _build_pg()
    real_factory = title_module.create_configured_model
    title_module.create_configured_model = _fake_model  # type: ignore[assignment]
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
            await connection.run_sync(AssistantBase.metadata.create_all)
        service = ConversationTitleService(fake_pg)  # type: ignore[arg-type]
        async with conversation_repository(fake_pg) as repo:  # type: ignore[arg-type]
            conversation = await repo.create(USER_ID, "新会话")

        FakeTitleModel.text = "  昨日华东区  GMV\n下滑归因  "
        await service.generate_and_update(USER_ID, conversation.id, "昨天华东 GMV 为什么掉")
        async with conversation_repository(fake_pg) as repo:  # type: ignore[arg-type]
            saved = await repo.get(USER_ID, conversation.id)
        assert saved is not None
        print(f"  生成标题 = {saved.title!r}")

        FakeTitleModel.text = "标" * 100
        await service.generate_and_update(USER_ID, conversation.id, "再来一次")
        async with conversation_repository(fake_pg) as repo:  # type: ignore[arg-type]
            saved = await repo.get(USER_ID, conversation.id)
        assert saved is not None
        print(f"  超长截断到 = {len(saved.title)} 字符")

        FakeTitleModel.text = "   "
        await service.generate_and_update(USER_ID, conversation.id, "空标题")
        async with conversation_repository(fake_pg) as repo:  # type: ignore[arg-type]
            saved = await repo.get(USER_ID, conversation.id)
        assert saved is not None
        print(f"  空标题不写库 = {len(saved.title) == 64}")

        await service.generate_and_update(USER_ID, conversation.id, "长" * 5000)
        print(f"  入模长度上限 = {FakeTitleModel.seen}")
    finally:
        title_module.create_configured_model = real_factory  # type: ignore[assignment]
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await engine.dispose()
        print(f"  临时 schema 已清理 = {SCHEMA}")


async def main() -> None:
    """依次验证八个部分。"""
    logger.remove()
    logger.add(lambda message: None, level="ERROR")
    show_protocol()
    show_resources()
    show_filesystem()
    await show_model_factory()
    await show_message_context()
    await show_task_activity()
    await show_tools()
    await show_manager()
    await show_title_service()


if __name__ == "__main__":
    from app.shared.async_runtime import run_async

    run_async(main())
