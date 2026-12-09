"""接口层端到端自检：真实 FastAPI 应用 + ASGI 传输，不连库不连模型。

路由匹配、参数校验、异常处理器、SSE 响应都走真实代码，只有依赖注入的资源
换成假实现。在项目根目录执行：uv run python -m app.assistant.check_api_http
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Self
from urllib.parse import unquote
from uuid import UUID, uuid4

import httpx
from loguru import logger

import main as app_main
from app.assistant.api import dependencies
from app.assistant.models import chat as schema
from app.identity.api.dependencies import _get_current_user

USER_ID = 1001
MISSING_ID = UUID("99999999-8888-7777-6666-555555555555")


class FakeSession:
    """只提供 begin()，让接口能进事务块。"""

    def begin(self) -> "FakeSession":
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


class FakeRepo:
    """内存版会话目录：create/get/list_by_user。"""

    def __init__(self) -> None:
        self.session = FakeSession()
        self.rows: dict[UUID, SimpleNamespace] = {}

    async def create(self, user_id: int, title: str, *, is_draft: bool = False):
        row = SimpleNamespace(
            id=uuid4(),
            title=title,
            is_draft=is_draft,
            user_id=user_id,
            update_at=None,
        )
        row.update_at = datetime.now(UTC)
        self.rows[row.id] = row
        return row

    async def get(self, user_id: int, conversation_id: UUID, **_kwargs):
        return self.rows.get(conversation_id)

    async def list_by_user(self, user_id: int):
        return list(self.rows.values())


class FakeTasks:
    """记录标题与删除任务是否被提交。"""

    def __init__(self) -> None:
        self.titles: list[tuple[int, UUID, str]] = []
        self.deletions: list[UUID] = []

    def generate_title(self, user_id: int, conversation_id: UUID, text: str) -> None:
        self.titles.append((user_id, conversation_id, text))

    def delete_conversation(self, user_id: int, conversation_id: UUID) -> None:
        self.deletions.append(conversation_id)


class FakeRuns:
    """内存版 Run 注册表。"""

    def __init__(self) -> None:
        self.running: set[UUID] = set()
        self.stopped: list[UUID] = []

    def running_conversation_ids(self, user_id: int) -> set[UUID]:
        return set(self.running)

    async def stop(self, user_id: int, conversation_id: UUID) -> bool:
        self.stopped.append(conversation_id)
        self.running.discard(conversation_id)
        return True


class FakeLifecycle:
    """删除受理：目录里没有就返回 False，接口转 404。"""

    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo

    async def request_conversation_deletion(
        self,
        user_id: int,
        conversation_id: UUID,
    ) -> bool:
        return conversation_id in self.repo.rows


class FakeTurns:
    """假回合服务：直接给两帧事件。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def start(self, user_id: int, conversation_id: UUID, message):
        self.calls.append(("start", user_id, conversation_id, message))
        return _events()

    async def resume(self, user_id: int, conversation_id: UUID):
        self.calls.append(("resume", user_id, conversation_id))
        return _events()


async def _events():
    yield schema.ChatStreamMessageDeltaEvent(
        type="message_delta",
        message_id="m-1",
        delta="华东区",
    )
    yield schema.ChatStreamDoneEvent(type="done")


class FakeAttachments:
    """假附件服务：返回固定字节。"""

    async def download(self, user_id: int, conversation_id: UUID, f_path: str) -> bytes:
        return b"# report\n"


async def main() -> None:
    """按接口顺序逐个打，全部走 ASGI，不起端口。"""
    logger.remove()
    logger.add(lambda message: None, level="ERROR")

    repo = FakeRepo()
    tasks = FakeTasks()
    runs = FakeRuns()
    lifecycle = FakeLifecycle(repo)
    turns = FakeTurns()
    app = app_main.app
    app.dependency_overrides[dependencies._get_conversation_pg_repo] = lambda: repo
    app.dependency_overrides[dependencies._get_conversation_tasks] = lambda: tasks
    app.dependency_overrides[dependencies._get_conversation_run_service] = lambda: runs
    app.dependency_overrides[dependencies._get_conversation_lifecycle_service] = (
        lambda: lifecycle
    )
    app.dependency_overrides[dependencies._get_conversation_turn_service] = lambda: turns
    app.dependency_overrides[dependencies._get_attachment_service] = lambda: FakeAttachments()
    app.dependency_overrides[dependencies._get_agent_manager] = lambda: SimpleNamespace()
    app.dependency_overrides[dependencies._get_sandbox_manager] = lambda: SimpleNamespace()
    app.dependency_overrides[_get_current_user] = lambda: SimpleNamespace(id=USER_ID)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            await _show_create(client, repo, tasks)
            await _show_list(client, runs)
            await _show_stream(client, turns, repo)
            await _show_attachment(client)
            await _show_errors(client)
        finally:
            app.dependency_overrides.clear()


async def _show_create(client, repo: FakeRepo, tasks: FakeTasks) -> None:
    """创建：标题截断、草稿不生成标题。"""
    print("\n创建对话：")
    long_text = "昨天华东区的 GMV 为什么下滑" * 6
    response = await client.post(
        "/api/v1/chat/create",
        json={"initial_message": long_text, "is_draft": False},
    )
    body = response.json()
    print(f"  状态码 = {response.status_code}")
    print(f"  标题长度 = {len(body['title'])}（消息 {len(long_text)} 字）")
    print(f"  初始 running = {body['running']}")
    print(f"  提交标题任务 = {len(tasks.titles) == 1}")

    draft = await client.post("/api/v1/chat/create", json={"is_draft": True})
    print(f"  草稿标题 = {draft.json()['title']}")
    print(f"  草稿不生成标题 = {len(tasks.titles) == 1}")
    print(f"  目录条数 = {len(repo.rows)}")


async def _show_list(client, runs: FakeRuns) -> None:
    """列表：running 取自进程内注册表。"""
    print("\n对话列表：")
    response = await client.get("/api/v1/chat/ls")
    rows = response.json()["conversations"]
    print(f"  条数 = {len(rows)}，初始 running 全为 False = "
          f"{not any(row['running'] for row in rows)}")
    runs.running.add(UUID(rows[0]["conversation_id"]))
    again = await client.get("/api/v1/chat/ls")
    flagged = [row for row in again.json()["conversations"] if row["running"]]
    print(f"  注册表里有的标 running = {len(flagged) == 1}")


async def _show_stream(client, turns: FakeTurns, repo: FakeRepo) -> None:
    """SSE：内容类型、响应头、帧格式。"""
    print("\n流式对话：")
    conversation_id = next(iter(repo.rows))
    response = await client.post(
        "/api/v1/chat/stream",
        json={
            "conversation_id": str(conversation_id),
            "message": {"parts": [{"type": "text", "text": "华东昨日 GMV"}]},
        },
    )
    frames = [chunk for chunk in response.text.split("\n\n") if chunk.strip()]
    types = [
        json.loads(frame[len("data: ") :])["type"]
        for frame in frames
        if frame.startswith("data: ")
    ]
    headers = {key.lower(): value for key, value in response.headers.items()}
    print(f"  状态码 = {response.status_code}，帧数 = {len(frames)}")
    print(f"  content-type = {headers['content-type']}")
    print(f"  Cache-Control = {headers['cache-control']}")
    print(f"  X-Accel-Buffering = {headers['x-accel-buffering']}")
    print(f"  事件序列 = {types}")
    print(f"  回合入参带上消息 = {turns.calls[0][3].parts[0].text}")

    stopped = await client.post(f"/api/v1/chat/{conversation_id}/stop")
    print(f"  停止状态码 = {stopped.status_code}")


async def _show_attachment(client) -> None:
    """附件：头部编码与内容回传。"""
    print("\n附件下载：")
    response = await client.get(
        "/api/v1/chat/attachment/get",
        params={"conversation_id": str(uuid4()), "f_path": "out/华东区 日报.md"},
    )
    print(f"  状态码 = {response.status_code}，字节数 = {len(response.content)}")
    print(f"  media_type = {response.headers['content-type']}")
    prefix, encoded = response.headers["content-disposition"].split("UTF-8''")
    print(f"  头部前缀 = {prefix}UTF-8''")
    print(f"  编码后还原 = {unquote(encoded)}")


async def _show_errors(client) -> None:
    """错误：404 走业务错误、422 走参数校验，都是 problem+json。"""
    print("\n错误响应：")
    missing = await client.get(f"/api/v1/chat/ls/{MISSING_ID}")
    print(f"  不存在的会话 = {missing.status_code}")
    print(f"  content-type = {missing.headers['content-type']}")
    print(f"  type 字段 = {missing.json()['type']}")

    bad = await client.post(
        "/api/v1/chat/stream",
        json={"conversation_id": "not-a-uuid", "message": {"parts": []}},
    )
    print(f"  非法请求体 = {bad.status_code}")
    print(f"  content-type = {bad.headers['content-type']}")
    print(f"  type 字段 = {bad.json()['type']}")

    gone = await client.post(
        "/api/v1/chat/delete",
        json={"conversation_ids": [str(MISSING_ID)]},
    )
    print(f"  删除不存在的会话 = {gone.status_code}")


if __name__ == "__main__":
    from app.shared.async_runtime import run_async

    run_async(main())
