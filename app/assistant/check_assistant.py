"""会话与消息投影自检：schema 转换、单条投影、产物指令、流式增量、会话目录仓库。

消息部分纯内存；会话目录部分连真实 PostgreSQL，但**建在临时 schema 里**，
跑完 DROP SCHEMA CASCADE，不碰 public。
在项目根目录执行：uv run python -m app.assistant.check_assistant
"""

from typing import Any
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from loguru import logger
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.assistant.messages import (
    MessageDeltaParser,
    langchain_message_to_schema,
    project_messages,
    reasoning_text,
    schema_to_human_message,
    update_messages,
)
from app.assistant.models import chat as chat_schema
from app.assistant.models.conversation import Conversation  # noqa: F401  建表要用
from app.assistant.repositories.conversation import conversation_repository
from app.shared.config.app_config import cfg
from app.shared.database.base import AssistantBase

CONVERSATION_ID = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
USER_ID = 7
SCHEMA = "chk_03_10"


class FakeSandbox:
    """假沙箱门面：只有批量校验产物会被投影层调用。"""

    def __init__(self, allowed: set[str]) -> None:
        self._allowed = allowed
        self.calls: list[str] = []

    async def resolve_artifacts(
        self, user_id: int, conversation_id: UUID, paths: list[str]
    ) -> dict[str, str | None]:
        """按白名单批量返回会话内相对路径。"""
        resolved: dict[str, str | None] = {}
        for path in paths:
            self.calls.append(path)
            resolved[path] = path.rsplit("/", 1)[-1] if path in self._allowed else None
        return resolved


def show_schema_to_human() -> None:
    """用户消息 schema 转成 HumanMessage。"""
    request = chat_schema.UserMessageRequest(
        parts=[chat_schema.TextContent(type="text", text="上个月华东的退货率")]
    )
    message = schema_to_human_message(request)
    assert message.id is not None
    print("用户消息转换：")
    print(f"  id 是 uuid = {len(message.id) == 36}")
    print(f"  content = {message.content}")
    print(f"  带 received_at = {'received_at' in message.additional_kwargs}")


async def show_single_message() -> None:
    """五类消息各投影一次。"""
    sandbox = FakeSandbox(set())
    print("\n单条消息投影：")
    cases: list[tuple[str, Any]] = [
        ("HumanMessage", HumanMessage(id="h1", content="你好")),
        (
            "AIMessage 带思考",
            AIMessage(
                id="a1",
                content="结论是下降",
                additional_kwargs={"reasoning_content": "先看口径"},
            ),
        ),
        (
            "AIMessage 带工具调用",
            AIMessage(
                id="a2",
                content="",
                tool_calls=[
                    {"name": "execute_sql", "args": {"sql": "SELECT 1"}, "id": "call_1"}
                ],
            ),
        ),
        (
            "ToolMessage",
            ToolMessage(id="t1", content="1 行", tool_call_id="call_1", name="execute_sql"),
        ),
        ("SystemMessage", SystemMessage(id="s1", content="你是分析师")),
    ]
    for label, message in cases:
        schema = await langchain_message_to_schema(
            message, sandbox, USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
        )
        assert schema is not None
        kinds = [part.type for part in schema.parts]
        print(f"  {label:22} role={schema.role:9} parts={kinds} finish={schema.finish_reason}")

    unknown = await langchain_message_to_schema(
        object(), sandbox, USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    print(f"  非 BaseMessage 子类      -> {unknown}")
    projected = await project_messages(
        [HumanMessage(id="h1", content="你好"), "不是消息", object()],
        sandbox,  # type: ignore[arg-type]
        USER_ID,
        CONVERSATION_ID,
    )
    print(f"  混杂列表投影后条数 = {len(projected)}")


async def show_artifacts() -> None:
    """产物指令：解析、剥离、代码块内不识别、无效路径保留。"""
    print("\n产物指令：")
    good = f"/data/{CONVERSATION_ID}/report.csv"
    sandbox = FakeSandbox({good})
    answer = AIMessage(
        id="a3",
        content=f"退货率下降 3 个点。\n[[DATAAGENT_ARTIFACT:{good}]]\n",
        response_metadata={"finish_reason": "stop"},
    )
    schema = await langchain_message_to_schema(
        answer, sandbox, USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    assert schema is not None
    assert isinstance(schema.parts[0], chat_schema.TextContent)
    print(f"  解析到附件 = {[a.f_path for a in schema.attachments or []]}")
    print(f"  附件 media_type = {[a.media_type for a in schema.attachments or []]}")
    print(f"  正文里的指令已剥离 = {'DATAAGENT_ARTIFACT' not in schema.parts[0].text}")

    fenced = AIMessage(
        id="a4",
        content="写法是这样：\n```\n[[DATAAGENT_ARTIFACT:/data/x/y.csv]]\n```\n",
        response_metadata={"finish_reason": "stop"},
    )
    schema = await langchain_message_to_schema(
        fenced, FakeSandbox(set()), USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    assert schema is not None
    assert isinstance(schema.parts[0], chat_schema.TextContent)
    print(f"  代码块里的指令不算附件 = {schema.attachments is None}")
    print(f"  代码块内容原样保留 = {'DATAAGENT_ARTIFACT' in schema.parts[0].text}")

    missing = AIMessage(
        id="a5",
        content="看这个 [[DATAAGENT_ARTIFACT:/data/x/none.csv]] 吧",
        response_metadata={"finish_reason": "stop"},
    )
    schema = await langchain_message_to_schema(
        missing, FakeSandbox(set()), USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    assert schema is not None
    print(f"  行内指令不识别 = {schema.attachments is None}")

    task = ToolMessage(
        id="t2",
        content=f"分析完成\n[[DATAAGENT_ARTIFACT:{good}]]\n",
        tool_call_id="call_2",
        name="task",
    )
    schema = await langchain_message_to_schema(
        task, sandbox, USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    assert schema is not None
    assert isinstance(schema.parts[0], chat_schema.ToolResultPart)
    print(f"  task 结果也解析附件 = {[a.f_path for a in schema.attachments or []]}")
    print(f"  task 结果里的指令已剥离 = {'DATAAGENT_ARTIFACT' not in schema.parts[0].content}")

    truncated = AIMessage(
        id="a6",
        content=f"被截断的回答\n[[DATAAGENT_ARTIFACT:{good}]]",
        response_metadata={"finish_reason": "length"},
    )
    schema = await langchain_message_to_schema(
        truncated, sandbox, USER_ID, CONVERSATION_ID  # type: ignore[arg-type]
    )
    assert schema is not None
    print(f"  截断的回答不解析附件 = {schema.attachments is None}")


def show_delta_parser() -> None:
    """流式增量：首次 reset，非模型增量忽略。"""
    print("\n流式增量：")
    parser = MessageDeltaParser()
    chunks = [
        ("思考", AIMessageChunk(id="m1", content="", additional_kwargs={"reasoning_content": "先"})),
        ("思考", AIMessageChunk(id="m1", content="", additional_kwargs={"reasoning_content": "再看"})),
        ("正文", AIMessageChunk(id="m1", content="结")),
        ("正文", AIMessageChunk(id="m1", content="论")),
        ("别的消息", AIMessageChunk(id="m2", content="另起")),
    ]
    for label, chunk in chunks:
        for kind, delta in parser.parse((chunk, {})):
            print(
                f"  {label:9} kind={kind:8} message={delta['message_id']} "
                f"reset={delta['reset']!s:5} delta={delta['delta']!r}"
            )
    print(f"  非二元组被忽略 = {list(parser.parse('不是增量')) == []}")
    print(f"  HumanMessage 被忽略 = {list(parser.parse((HumanMessage(content='x'), {}))) == []}")
    chunk = AIMessageChunk(id="m3", content="")
    print(f"  reasoning_text 读 additional_kwargs = {reasoning_text(AIMessage(id='z', content='', additional_kwargs={'reasoning_content': '想一想'}))!r}")
    print(f"  空增量不产出 = {list(parser.parse((chunk, {}))) == []}")


def show_update_messages() -> None:
    """从节点更新里提消息。"""
    print("\n节点更新提取：")
    payload = {
        "model": {
            "messages": [
                AIMessage(id="a1", content="跑完了"),
                HumanMessage(id="h1", content="用户"),
                ToolMessage(id="t1", content="结果", tool_call_id="c1", name="shell"),
            ]
        },
        "other_node": {"messages": [AIMessage(id="a9", content="不该出现")]},
    }
    got = [(type(m).__name__, m.id) for m in update_messages(payload)]
    print(f"  提取到 = {got}")
    print(f"  非 Mapping 输入 = {list(update_messages(['x'])) == []}")


def _build_pg() -> tuple[Any, Any]:
    """在临时 schema 上建一套会话表，返回 (engine, 假 PG 管理器)。"""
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
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class _PG:
        """只提供 session() 的假管理器，好让 conversation_repository 能用。"""

        session = session_factory

    return engine, _PG()


async def show_repository() -> None:
    """会话目录仓库：建、查、列、改、标记删除、物理删除。"""
    engine, fake_pg = _build_pg()
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
            await connection.run_sync(AssistantBase.metadata.create_all)

        print("\n会话目录仓库（临时 schema）：")
        async with conversation_repository(fake_pg) as repo:  # type: ignore[arg-type]
            created = await repo.create(USER_ID, "新会话")
            print(f"  建会话 = {created.title!r}，草稿 = {created.is_draft}")
            draft = await repo.create(USER_ID, "草稿会话", is_draft=True)
            other = await repo.create(USER_ID + 1, "别人的会话")

            got = await repo.get(USER_ID, created.id)
            print(f"  按 ID 取到 = {got.title if got else None!r}")
            print(f"  别人的会话取不到 = {(await repo.get(USER_ID, other.id)) is None}")

            listed = await repo.list_by_user(USER_ID)
            print(f"  列表（不含草稿）= {[c.title for c in listed]}")

            await repo.update(USER_ID, created.id, title="改过名的会话")
            renamed = await repo.get(USER_ID, created.id)
            assert renamed is not None
            print(f"  改名后 = {renamed.title!r}，update_at 变了 = {renamed.update_at > created.create_at}")

            await repo.update(USER_ID, created.id, deletion_requested_at=renamed.update_at)
            print(f"  标记删除后默认查不到 = {(await repo.get(USER_ID, created.id)) is None}")
            print(
                "  include_deleting 能查到 = "
                f"{(await repo.get(USER_ID, created.id, include_deleting=True)) is not None}"
            )
            pending = await repo.list_pending_deletions(limit=10)
            print(f"  待物理清理 = {[c.title for c in pending]}")

            expired = await repo.list_expired_drafts(renamed.update_at, limit=10)
            print(f"  过期草稿 = {[c.title for c in expired]}")
            print(f"  草稿 id 对得上 = {expired and expired[0].id == draft.id}")

            await repo.delete(USER_ID, created.id)
            print(f"  物理删除后 = {(await repo.get(USER_ID, created.id, include_deleting=True)) is None}")
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await engine.dispose()
        print(f"  临时 schema 已清理 = {SCHEMA}")


async def main() -> None:
    """依次验证五部分。"""
    logger.remove()
    logger.add(lambda message: None, level="ERROR")
    show_schema_to_human()
    await show_single_message()
    await show_artifacts()
    show_delta_parser()
    show_update_messages()
    await show_repository()


if __name__ == "__main__":
    from app.shared.async_runtime import run_async

    run_async(main())
