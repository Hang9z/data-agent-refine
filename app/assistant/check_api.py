"""接口层自检：路由表、依赖装配、SSE 帧、资源所有权与启动顺序。

全部离线：路由和依赖用真实 FastAPI 应用生成，SSE 用假事件流，
资源清单调真实的 _create_resources（只构造不联网），lifespan 用假资源记录调用顺序。
在项目根目录执行：uv run python -m app.assistant.check_api
"""

import asyncio
import inspect
import json
from contextlib import AsyncExitStack, suppress
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import unquote
from uuid import UUID

from fastapi import FastAPI
from fastapi import params as fastapi_params
from loguru import logger

import app.runtime as runtime_module
import main as app_main
from app.assistant.api import attachments, dependencies
from app.assistant.api import chat as chat_api
from app.assistant.models import chat as schema

USER_ID = 1001
CONVERSATION_ID = UUID("11111111-2222-3333-4444-555555555555")


def _wrap(items, separator, indent, width=72):
    """把一串短名字折成多行，避免终端里被硬换行打断。"""
    lines: list[str] = []
    current = indent
    for item in items:
        piece = item if not current.strip() else separator + item
        if current.strip() and len(current) + len(piece) > width:
            lines.append(current)
            current = indent + item
            continue
        current += piece
    if current.strip():
        lines.append(current)
    return lines


def _dep_names(handler) -> list[str]:
    """取出接口签名里所有 Depends 背后的依赖函数名。"""
    names: list[str] = []
    for parameter in inspect.signature(handler).parameters.values():
        for meta in getattr(parameter.annotation, "__metadata__", ()):
            if isinstance(meta, fastapi_params.Depends) and meta.dependency is not None:
                names.append(meta.dependency.__name__)
    return names


ENDPOINTS = (
    chat_api.api_create_conversation,
    chat_api.api_delete_conversations,
    chat_api.api_get_conversations,
    chat_api.api_get_messages,
    chat_api.api_stream_chat,
    chat_api.api_resume_chat,
    chat_api.api_get_conversation_run_status,
    chat_api.api_subscribe_conversation_run,
    chat_api.api_stop_conversation_run,
    attachments.api_get_attachment,
)


def show_routes() -> None:
    """路由表与统一错误响应声明。"""
    print("\n路由表：")
    paths = app_main.app.openapi()["paths"]
    rows = [
        (method.upper(), path)
        for path, operations in sorted(paths.items())
        for method in operations
    ]
    for method, path in rows:
        print(f"  {method:<5} {path}")

    declared = 0
    for operations in paths.values():
        for operation in operations.values():
            content = operation["responses"].get("422", {}).get("content", {})
            declared += "application/problem+json" in content
    print(f"  共 {len(rows)} 条，422 声明 problem+json = {declared}")
    stream_ok = "text/event-stream" in paths["/api/v1/chat/stream"]["post"]["responses"][
        "200"
    ]["content"]
    print(f"  /stream 200 声明 SSE = {stream_ok}")


def show_dependencies() -> None:
    """八个别名指向哪个类型，九个聊天接口各自挂哪些依赖。"""
    print("\n依赖装配：")
    aliases = {
        name: value
        for name, value in vars(dependencies).items()
        if name.endswith("Dep")
        and value.__metadata__[0].dependency.__module__ == dependencies.__name__
    }
    print(f"  别名 {len(aliases)} 个：")
    for name in sorted(aliases):
        print(f"    {name:<34}{aliases[name].__origin__.__name__}")

    repo_dependency = cast(Any, dependencies.ConversationPGRepoDep).__metadata__[
        0
    ].dependency
    print(f"  仓库依赖为异步生成器 = {inspect.isasyncgenfunction(repo_dependency)}")
    print("  接口 -> 依赖函数：")
    for handler in ENDPOINTS:
        names = _dep_names(handler)
        print(f"    {handler.__name__}（{len(names)}）")
        for line in _wrap(names, " ", "      "):
            print(line)


def _fake_events(payloads, closed: list[bool], delay: float = 0.0):
    """按顺序吐事件；结束或被关闭都记一笔，用来判断有没有 aclose。"""

    async def generator():
        try:
            if delay:
                await asyncio.sleep(delay)
            for payload in payloads:
                yield payload
        finally:
            closed.append(True)

    return generator()


def _endless_events(closed: list[bool], gate: asyncio.Event):
    """吐一条就挂住，模拟长时间没有新事件、订阅者被客户端断开。"""

    async def generator():
        try:
            yield schema.ChatStreamDoneEvent(type="done")
            await gate.wait()
        finally:
            closed.append(True)

    return generator()


async def show_sse_frames() -> None:
    """正常结束：每帧 data 前缀 + 两个换行，事件源被关掉。"""
    print("\nSSE 帧：")
    closed: list[bool] = []
    payloads = [
        schema.ChatStreamSubagentStatusEvent(
            type="subagent_status",
            delegation_id="call_1",
            agent_type="analyst",
            status="running",
        ),
        schema.ChatStreamMessageDeltaEvent(
            type="message_delta",
            message_id="m-1",
            delta="华东区",
        ),
        schema.ChatStreamDoneEvent(type="done"),
    ]
    frames = [
        frame
        async for frame in chat_api._stream_run_events(
            CONVERSATION_ID,
            _fake_events(payloads, closed),
        )
    ]
    types = [json.loads(frame[len("data: ") :])["type"] for frame in frames]
    well_formed = all(
        frame.startswith("data: ") and frame.endswith("\n\n") for frame in frames
    )
    print(f"  帧数 = {len(frames)}，格式合规 = {well_formed}")
    print(f"  事件类型 = {types}")
    print(f"  事件源已关闭 = {closed == [True]}")


async def show_heartbeat() -> None:
    """首个事件迟迟不来时，先发注释帧占住连接。"""
    print("\n心跳：")
    original = chat_api._SSE_HEARTBEAT_SECONDS
    chat_api._SSE_HEARTBEAT_SECONDS = 0.05
    closed: list[bool] = []
    try:
        frames = [
            frame
            async for frame in chat_api._stream_run_events(
                CONVERSATION_ID,
                _fake_events([schema.ChatStreamDoneEvent(type="done")], closed, delay=0.2),
            )
        ]
    finally:
        chat_api._SSE_HEARTBEAT_SECONDS = original
    keepalive = [frame for frame in frames if frame.startswith(":")]
    print(f"  心跳帧数 = {len(keepalive)}（0.2s 等待 / 0.05s 间隔）")
    print(f"  心跳内容 = {keepalive[0]!r}")
    print(f"  心跳不带 data 前缀 = {not any(f.startswith('data:') for f in keepalive)}")


async def show_disconnect() -> None:
    """客户端断开：只取消当前订阅，事件源照常关闭。"""
    print("\n断连清理：")
    closed: list[bool] = []
    gate = asyncio.Event()

    async def consume() -> None:
        async for _frame in chat_api._stream_run_events(
            CONVERSATION_ID,
            _endless_events(closed, gate),
        ):
            pass

    consumer = asyncio.ensure_future(consume())
    await asyncio.sleep(0.05)
    consumer.cancel()
    with suppress(asyncio.CancelledError):
        await consumer
    print(f"  取消后订阅结束 = {consumer.done()}")
    print(f"  事件源已关闭 = {closed == [True]}")


def show_response_headers() -> None:
    """SSE 响应头：不缓存、关掉反向代理缓冲。"""
    print("\n响应头：")
    response = chat_api._sse_response(CONVERSATION_ID, _fake_events([], []))
    headers = {key.lower(): value for key, value in response.headers.items()}
    print(f"  media_type = {response.media_type}")
    print(f"  Cache-Control = {headers['cache-control']}")
    print(f"  X-Accel-Buffering = {headers['x-accel-buffering']}")


async def show_attachment() -> None:
    """附件下载：参数透传、类型推断、中文文件名按 RFC 5987 编码。"""
    print("\n附件下载：")

    class FakeAttachmentService:
        def __init__(self) -> None:
            self.args: tuple[int, UUID, str] | None = None

        async def download(self, user_id, conversation_id, f_path):
            self.args = (user_id, conversation_id, f_path)
            return b"order_id,gmv\n1,100\n"

    service = FakeAttachmentService()
    response = await attachments.api_get_attachment(
        conversation_id=CONVERSATION_ID,
        f_path="out/华东区 日报.md",
        service=service,  # type: ignore[arg-type]
        current_user=SimpleNamespace(id=USER_ID),  # type: ignore[arg-type]
    )
    disposition = response.headers["content-disposition"]
    encoded = disposition.split("UTF-8''")[1]
    assert service.args is not None
    print(f"  透传 user_id / f_path = {service.args[0]} / {service.args[2]}")
    print(f"  media_type = {response.media_type}")
    print(f"  Content-Disposition 键 = {disposition.split(';')[0]}")
    print(f"  文件名还原 = {unquote(encoded)}")
    unknown = await attachments.api_get_attachment(
        conversation_id=CONVERSATION_ID,
        f_path="out/no_ext",
        service=service,  # type: ignore[arg-type]
        current_user=SimpleNamespace(id=USER_ID),  # type: ignore[arg-type]
    )
    print(f"  推断不出时回退 = {unknown.media_type}")


class _RecordingStack(AsyncExitStack):
    """记录登记顺序和真实关闭顺序的退出栈。"""

    def __init__(self) -> None:
        super().__init__()
        self.pushed: list[int] = []
        self.exited: list[int] = []

    def push_async_callback(self, callback, /, *args, **kwargs):
        token = id(callback.__self__)
        self.pushed.append(token)

        async def wrapper(*inner_args, **inner_kwargs):
            self.exited.append(token)
            return await callback(*inner_args, **inner_kwargs)

        return super().push_async_callback(wrapper, *args, **kwargs)


async def show_resources() -> None:
    """十四个资源、十一个关闭回调，退出时严格逆序。"""
    print("\n资源所有权：")
    stack = _RecordingStack()
    resources = runtime_module._create_resources(stack)
    fields = list(runtime_module.WebResources.__slots__)
    labels = {id(getattr(resources, name)): name for name in fields}
    print(f"  字段 {len(fields)} 个，关闭回调 {len(stack.pushed)} 个")
    await stack.aclose()
    built = [labels[token] for token in stack.pushed]
    closed = [labels[token] for token in stack.exited]
    print("  构造顺序：")
    for line in _wrap(built, " -> ", "    "):
        print(line)
    print(f"  关闭顺序为逆序 = {closed == built[::-1]}")
    print(f"  没有关闭回调的 = {sorted(set(fields) - set(built))}")


async def show_lifespan() -> None:
    """启动阶段先开池建表、后起沙箱模型，最后才让后台任务开扫。"""
    print("\n启动顺序：")
    calls: list[str] = []

    def recorder(name: str):
        async def record(*_args, **_kwargs) -> None:
            calls.append(name)

        return record

    class FakePool:
        def __init__(self) -> None:
            self.open = recorder("pool.open")

    class FakeCheckpointer:
        def __init__(self) -> None:
            self.setup = recorder("checkpointer.setup")

    class FakeSandbox:
        def __init__(self) -> None:
            self.init = recorder("sandbox.init")

    class FakeAgents:
        def __init__(self) -> None:
            self.init = recorder("agents.init")

    class FakePostgres:
        def __init__(self, tag: str) -> None:
            self.init_tables = recorder(f"{tag}.init_tables")

    class FakeTasks:
        def __init__(self) -> None:
            self.start = lambda: calls.append("tasks.start")

    fake = SimpleNamespace(
        checkpoint_pool=FakePool(),
        checkpointer=FakeCheckpointer(),
        sandbox=FakeSandbox(),
        agents=FakeAgents(),
        auth=FakePostgres("auth"),
        meta=FakePostgres("meta"),
        assistant=FakePostgres("assistant"),
        tasks=FakeTasks(),
    )
    original = runtime_module._create_resources
    runtime_module._create_resources = lambda stack: fake  # type: ignore[assignment]
    app = FastAPI()
    try:
        async with runtime_module.lifespan(app):
            inside = getattr(app.state, "resources", None) is fake
    finally:
        runtime_module._create_resources = original  # type: ignore[assignment]

    expected = [
        "pool.open",
        "checkpointer.setup",
        "sandbox.init",
        "agents.init",
        "auth.init_tables",
        "meta.init_tables",
        "assistant.init_tables",
        "tasks.start",
    ]
    print(f"  运行中取到资源 = {inside}")
    print(f"  退出后已清除 = {not hasattr(app.state, 'resources')}")
    print(f"  调用 {len(calls)} 次，顺序符合预期 = {calls == expected}")
    for line in _wrap(calls, " -> ", "    "):
        print(line)


async def main() -> None:
    """依次验证七个部分。"""
    logger.remove()
    logger.add(lambda message: None, level="ERROR")
    show_routes()
    show_dependencies()
    await show_sse_frames()
    await show_heartbeat()
    await show_disconnect()
    show_response_headers()
    await show_attachment()
    await show_resources()
    await show_lifespan()


if __name__ == "__main__":
    from app.shared.async_runtime import run_async

    run_async(main())
