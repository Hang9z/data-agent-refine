"""会话管理与 Agent SSE 流式交互路由。"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Response, status
from fastapi.responses import StreamingResponse
from loguru import logger

from app.assistant import errors as chat_error
from app.assistant.api.dependencies import (
    AgentManagerDep,
    ConversationLifecycleServiceDep,
    ConversationPGRepoDep,
    ConversationRunServiceDep,
    ConversationTasksDep,
    ConversationTurnServiceDep,
    SandboxManagerDep,
)
from app.assistant.models import chat as chat_schema
from app.assistant.services import conversation as conversation_service
from app.identity.api.dependencies import CurrentUserDep
from app.shared.observability import context

router = APIRouter(tags=["chat"])
# 15 秒没事件就发一行注释帧：中间的 Nginx / 网关普遍 30~60 秒断空闲连接，
# 心跳比它短一半，才不会在长工具调用期间被悄悄掐断
_SSE_HEARTBEAT_SECONDS = 15


@router.post("/create", status_code=status.HTTP_201_CREATED)
async def api_create_conversation(
    body: chat_schema.CreateConversationRequest,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    tasks: ConversationTasksDep,
) -> chat_schema.ConversationResponse:
    """创建新对话。"""
    # 被谁调：前端"新建对话"发起 POST /api/v1/chat/create——每次新建一次
    # 参数：
    #   body: chat_schema.CreateConversationRequest —— initial_message（可空）、
    #   is_draft（草稿标记）
    #   conversation_repo: ConversationPGRepoDep —— 请求级会话仓库（带 session）
    #   current_user: CurrentUserDep —— 登录态；tasks: ConversationTasksDep —— 后台任务入口
    # 返回：
    #   chat_schema.ConversationResponse —— conversation_id / title / update_at /
    #   running=False（刚建必然没在跑）
    # 怎么做（建会话 → 投标题任务 → 返回）：
    #   1. initial_message 去首尾空白
    #   2. conversation_repo.session.begin() 事务里 create：标题直接用首条消息前
    #      64 字顶上（conversations.title 是 String(64)），空消息落默认名"新对话"
    #   3. 有消息且不是草稿 → tasks.generate_title 丢后台，首字延迟不被标题拖慢
    #   4. 日志 + 返回响应
    #   数据流：body → repo.create（库）→ tasks.generate_title（后台）→ 模型改标题；
    #   接口本身只写库 + 提交任务，不碰 Agent
    # 例：initial_message 为空 → 标题"新对话"，不触发标题任务
    user_id = current_user.id
    initial_message = (body.initial_message or "").strip()
    async with conversation_repo.session.begin():
        conversation = await conversation_repo.create(
            user_id,
            # 标题直接用首条消息前 64 字顶上（conversations.title 是 String(64)）；
            # 空消息就落一个默认名，列表页永远有字可显示
            initial_message[:64] or "新对话",
            is_draft=body.is_draft,
        )
    if initial_message and not body.is_draft:
        tasks.generate_title(
            user_id,
            conversation.id,
            initial_message,
        )

    logger.info(
        f"创建对话: conversation_id={conversation.id}, is_draft={conversation.is_draft}"
    )
    return chat_schema.ConversationResponse(
        conversation_id=conversation.id,
        title=conversation.title,
        update_at=conversation.update_at,
        running=False,
    )


@router.post("/delete")
async def api_delete_conversations(
    body: chat_schema.DeleteConversationRequest,
    current_user: CurrentUserDep,
    lifecycle: ConversationLifecycleServiceDep,
    tasks: ConversationTasksDep,
) -> None:
    """删除对话。"""
    # 被谁调：前端批量删除发起 POST /api/v1/chat/delete——每次批量一次
    # 参数：
    #   body: chat_schema.DeleteConversationRequest —— conversation_ids 列表
    #   current_user: CurrentUserDep —— 登录态
    #   lifecycle: ConversationLifecycleServiceDep —— 删除受理；tasks: 后台任务入口
    # 返回：None —— 成功即 200 空响应；受理失败整单 404
    # 怎么做（逐个受理 → 提交补偿任务）：
    #   1. 逐个 id 调 lifecycle.request_conversation_deletion：返回 False
    #      （会话不存在 / 不属于该用户）→ 直接抛 ConversationNotFoundError，
    #      后面的 id 不再处理——部分成功不报，前端不知道该刷新哪几个
    #   2. 落库成功后 tasks.delete_conversation 提交后台清理
    #   3. 提交任务失败只记日志不报错：删除标记已落库，周期任务会补偿
    #   数据流：body.conversation_ids → lifecycle 落删除标记（库）
    #   → tasks 后台清 Checkpoint / 容器 / 记录
    # 例：三个 id 里第二个不属于当前用户 → 请求 404，第一个的删除标记已经落库
    user_id = current_user.id

    # 受理失败（会话不存在）直接 404：这一条链上任何一步失败都不能只报“部分成功”，
    # 否则前端不知道该刷新哪几个
    for conversation_id in body.conversation_ids:
        if not await lifecycle.request_conversation_deletion(
            user_id,
            conversation_id,
        ):
            raise chat_error.ConversationNotFoundError
        try:
            # 提交后台任务失败不算接口失败：删除标记已经落库，周期任务会补上。
            # 只记日志，不让用户看到“删除失败”然后发现会话已经不见了
            tasks.delete_conversation(user_id, conversation_id)
        except Exception:  # noqa: BLE001
            logger.exception(
                f"提交会话删除任务失败，等待定时补偿: conversation_id={conversation_id}"
            )

    logger.info(f"删除对话: conversation_ids={body.conversation_ids}")


@router.get("/ls")
async def api_get_conversations(
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> chat_schema.ConversationListResponse:
    """获取所有对话。"""
    # 被谁调：前端会话列表页发起 GET /api/v1/chat/ls——每次刷新列表一次
    # 参数：
    #   conversation_repo: ConversationPGRepoDep —— 请求级会话仓库
    #   current_user: CurrentUserDep —— 登录态；runs: ConversationRunServiceDep —— Run 注册表
    # 返回：
    #   chat_schema.ConversationListResponse —— conversations 列表，每项含
    #   conversation_id / title / update_at / running
    # 怎么做（两路数据合并）：
    #   1. repo.list_by_user(user_id)：库里的全部会话（含标题、时间）
    #   2. runs.running_conversation_ids(user_id)：进程内注册表的执行中集合
    #   3. 逐项装配响应，running = id 在执行中集合里——它是内存态，不是库字段
    #   数据流：库（持久态）+ Run 注册表（瞬时态）→ ConversationListResponse
    # 例：会话在后台跑 SQL → 列表页该项显示"执行中"
    user_id = current_user.id
    conversations = await conversation_repo.list_by_user(user_id)
    running_conversation_ids = runs.running_conversation_ids(user_id)
    logger.info(f"获取对话列表: conversation_ids={[item.id for item in conversations]}")
    return chat_schema.ConversationListResponse(
        conversations=[
            chat_schema.ConversationResponse(
                conversation_id=item.id,
                title=item.title,
                update_at=item.update_at,
                # running 来自进程内 Run 注册表，不是库里的字段：列表页据此显示“执行中”
                running=item.id in running_conversation_ids,
            )
            for item in conversations
        ]
    )


@router.get("/ls/{conversation_id}")
async def api_get_messages(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    agents: AgentManagerDep,
    sandbox: SandboxManagerDep,
) -> chat_schema.MessageListResponse:
    """从 LangGraph 状态获取某个对话的所有消息。"""
    # 被谁调：前端打开会话窗口发起 GET /api/v1/chat/ls/{conversation_id}——
    #         每次进入 / 刷新会话一次
    # 参数：
    #   conversation_id: UUID —— 路径参数
    #   conversation_repo: ConversationPGRepoDep —— 会话仓库；
    #   current_user: CurrentUserDep —— 登录态
    #   agents: AgentManagerDep —— 读检查点用；sandbox: SandboxManagerDep —— 附件路径用
    # 返回：
    #   chat_schema.MessageListResponse —— messages 列表（投影后的前端消息结构）
    # 怎么做（校验存在 → 读图状态投影）：
    #   1. repo.get(user_id, conversation_id)：查不到抛 ConversationNotFoundError
    #   2. conversation_service.list_messages(agents, sandbox, user_id,
    #      conversation_id)：内部经 AgentManager 读 LangGraph 检查点，
    #      把图状态里的消息投影成前端结构（services 层逻辑在 03_12）
    #   数据流：LangGraph checkpoint → list_messages 投影 → MessageListResponse
    # 例：会话跑了一半 → 返回已落 checkpoint 的用户消息与 AI 回复
    user_id = current_user.id
    conversation = await conversation_repo.get(user_id, conversation_id)
    if conversation is None:
        raise chat_error.ConversationNotFoundError
    messages = await conversation_service.list_messages(
        agents,
        sandbox,
        user_id,
        conversation_id,
    )
    logger.info(
        f"获取消息列表: conversation_id={conversation_id}, count={len(messages)}"
    )
    return chat_schema.MessageListResponse(messages=messages)


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        200: {
            "model": chat_schema.ChatStreamEvent,
            "description": "每个 SSE data 帧均为 ChatStreamEvent JSON",
            "content": {
                "text/event-stream": {
                    "schema": {"$ref": "#/components/schemas/ChatStreamEvent"}
                }
            },
        }
    },
)
async def api_stream_chat(
    body: chat_schema.ChatStreamRequest,
    turns: ConversationTurnServiceDep,
    current_user: CurrentUserDep,
) -> StreamingResponse:
    """启动后台对话回合并订阅 Agent 事件。"""
    # 被谁调：前端发消息发起 POST /api/v1/chat/stream——每个新回合一次
    # 参数：
    #   body: chat_schema.ChatStreamRequest —— conversation_id + message
    #   turns: ConversationTurnServiceDep —— 回合用例；current_user: CurrentUserDep
    # 返回：
    #   StreamingResponse —— text/event-stream；每个 data 帧是 ChatStreamEvent JSON
    # 怎么做（设日志上下文 → 启动回合 → 统一 SSE 响应）：
    #   1. context.user_id_ctx.set(str(user_id))——流式响应在请求返回后还在跑日志，
    #      ContextVar 把 user_id 带进那些日志（三个流式端点都要设）
    #   2. await turns.start(user_id, body.conversation_id, body.message)：后台
    #      建 Run 并返回事件 AsyncGenerator
    #   3. _sse_response 包装：心跳、断连清理、响应头都在那里
    #   数据流：body.message → turns.start → AgentManager 编译图执行
    #   → 事件流 → _stream_run_events → SSE 帧 → 前端
    # 例：用户发"查上周销量" → 本接口立刻返回流，Agent 事件逐帧推给前端
    user_id = current_user.id
    # 流式响应在请求返回之后还在跑日志，ContextVar 把 user_id 带到那些日志里；
    # 三个流式端点都要设，否则 SSE 期间的日志没有用户标识
    context.user_id_ctx.set(str(user_id))
    events = await turns.start(user_id, body.conversation_id, body.message)
    return _sse_response(body.conversation_id, events)


@router.post("/{conversation_id}/resume", response_class=StreamingResponse)
async def api_resume_chat(
    conversation_id: UUID,
    turns: ConversationTurnServiceDep,
    current_user: CurrentUserDep,
) -> StreamingResponse:
    """从中断的 Planner Checkpoint 继续当前用户回合。"""
    # 被谁调：前端断线重连发起 POST /api/v1/chat/{id}/resume——
    #         每次恢复一次（前提 can_resume_planner 为 True）
    # 参数：
    #   conversation_id: UUID —— 路径参数；turns: ConversationTurnServiceDep —— 回合用例
    #   current_user: CurrentUserDep —— 登录态
    # 返回：
    #   StreamingResponse —— 同 /stream 的 SSE 事件流
    # 怎么做（与 /stream 同构，只是入口不同）：
    #   1. context.user_id_ctx.set(str(user_id)) 同样设日志上下文
    #   2. await turns.resume(user_id, conversation_id)：从检查点恢复执行，
    #      返回事件流
    #   3. _sse_response 统一包装
    #   数据流：checkpoint（上次中断处）→ turns.resume → 图从 next 节点续跑
    #   → 事件流 → SSE
    # 例：进程重启后用户刷新页面 → resume 接着跑完剩余节点
    user_id = current_user.id
    context.user_id_ctx.set(str(user_id))
    events = await turns.resume(user_id, conversation_id)
    return _sse_response(conversation_id, events)


@router.get("/{conversation_id}/run")
async def api_get_conversation_run_status(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> chat_schema.ConversationRunStatusResponse:
    """查询 Conversation 是否有正在后台执行的 Planner Run。"""
    # 被谁调：前端轮询会话状态发起 GET /api/v1/chat/{id}/run——每次轮询一次
    # 参数：
    #   conversation_id: UUID —— 路径参数
    #   conversation_repo: ConversationPGRepoDep —— 会话仓库
    #   current_user: CurrentUserDep —— 登录态；runs: ConversationRunServiceDep —— Run 注册表
    # 返回：
    #   chat_schema.ConversationRunStatusResponse —— running: bool
    # 怎么做（先验存在再查注册表）：
    #   1. repo.get(user_id, conversation_id)：查不到抛 ConversationNotFoundError
    #   2. runs.is_running(user_id, conversation_id) 查进程内注册表
    #   数据流：Run 注册表（瞬时态）→ running 布尔 → 前端决定显示"恢复"还是"输入框"
    # 例：Run 还在跑 → running=True，前端展示"执行中"并可订阅 /events
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    return chat_schema.ConversationRunStatusResponse(
        running=runs.is_running(user_id, conversation_id)
    )


@router.get("/{conversation_id}/events", response_class=StreamingResponse)
async def api_subscribe_conversation_run(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> StreamingResponse:
    """订阅已经启动的后台 Planner Run。"""
    # 被谁调：前端刷新 / 换设备后重新接上正在跑的 Run——
    #         GET /api/v1/chat/{id}/events，每次重连一次
    # 参数：
    #   conversation_id: UUID —— 路径参数
    #   conversation_repo: ConversationPGRepoDep —— 会话仓库
    #   current_user: CurrentUserDep —— 登录态；runs: ConversationRunServiceDep —— Run 注册表
    # 返回：
    #   StreamingResponse —— 同 /stream 的 SSE 事件流（订阅的是已存在的 Run）
    # 怎么做（验存在 → 订阅 → 统一 SSE 包装）：
    #   1. repo.get：查不到抛 ConversationNotFoundError
    #   2. context.user_id_ctx.set(str(user_id)) 设日志上下文（与 /stream 一致）
    #   3. runs.subscribe(user_id, conversation_id) 拿该 Run 的事件流
    #   4. _sse_response 包装心跳与清理
    #   数据流：已有 Run 的广播队列 → subscribe → 事件流 → SSE
    # 例：用户刷新浏览器 → /events 从头接上事件，不重新起 Run
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    context.user_id_ctx.set(str(user_id))
    events = runs.subscribe(user_id, conversation_id)
    return _sse_response(conversation_id, events)


@router.post("/{conversation_id}/stop", status_code=status.HTTP_204_NO_CONTENT)
async def api_stop_conversation_run(
    conversation_id: UUID,
    conversation_repo: ConversationPGRepoDep,
    current_user: CurrentUserDep,
    runs: ConversationRunServiceDep,
) -> Response:
    """由用户显式停止 Conversation 当前的 Planner Run。"""
    # 被谁调：前端点"停止"发起 POST /api/v1/chat/{id}/stop——每次停止一次
    # 参数：
    #   conversation_id: UUID —— 路径参数
    #   conversation_repo: ConversationPGRepoDep —— 会话仓库
    #   current_user: CurrentUserDep —— 登录态；runs: ConversationRunServiceDep —— Run 注册表
    # 返回：
    #   Response —— 204 无内容
    # 怎么做（验存在 → 停 Run）：
    #   1. repo.get：查不到抛 ConversationNotFoundError
    #   2. await runs.stop(user_id, conversation_id)：取消 Run 的 asyncio Task，
    #      task_activity 中间件会随之发出 cancelled 状态事件
    #   数据流：runs.stop → Task 取消 → LangGraph 中断 → checkpoint 留存，
    #   之后可 resume
    # 例：用户看到 Explorer 跑偏了 → stop → 再发一条修正消息继续
    user_id = current_user.id
    if await conversation_repo.get(user_id, conversation_id) is None:
        raise chat_error.ConversationNotFoundError
    await runs.stop(user_id, conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _stream_run_events(
    conversation_id: UUID,
    events: AsyncGenerator[chat_schema.ChatStreamEventPayload],
) -> AsyncIterator[str]:
    """把后台 Run 事件投影为 SSE；连接断开只取消当前订阅。"""
    # 被谁调：StreamingResponse 内部逐帧调用（/stream、/resume、/events 三个端点
    #         共用）——每条连接一个生成器实例，推到连接断开或事件耗尽
    # 参数：
    #   conversation_id: UUID —— 只用于断连日志
    #   events: AsyncGenerator[chat_schema.ChatStreamEventPayload] —— Run 服务
    #   的广播队列读端（turns.start / turns.resume / runs.subscribe 的返回）
    # 返回：
    #   AsyncIterator[str] —— SSE 帧："data: {json}\n\n" 或心跳 ": keep-alive\n\n"
    # 怎么做（取事件 + 超时心跳 + 清理）：
    #   1. asyncio.create_task(anext(events), name=...) 把"取下一个事件"变成 Task
    #      ——create_task 只收协程、可命名，卡死时从任务名能看出是哪条连接
    #   2. asyncio.wait({task}, timeout=_SSE_HEARTBEAT_SECONDS)：15 秒没事件
    #      yield 心跳后继续等（网关 30~60 秒断空闲连接，心跳比它短一半）
    #   3. 事件到达 → yield "data: {model_dump_json()}\n\n"，再起下一个 Task；
    #      StopAsyncIteration → 结束循环
    #   4. CancelledError（客户端断开）记日志后上抛；finally 取消未完成 Task
    #      并 events.aclose()——连接断开只影响本订阅，不影响 Run 本身
    #   数据流：Run 广播队列 → events → 本生成器 → StreamingResponse → 浏览器
    # 例：一次 SQL 跑 40 秒 → 中间发出 2 次心跳，连接不会被掐
    next_message_task: asyncio.Task[chat_schema.ChatStreamEventPayload] | None = None
    try:
        # 把“取下一个事件”做成独立 Task，才能和超时一起 wait：
        # 直接 await anext 没法加超时，心跳就发不出去
        next_message_task = asyncio.create_task(
            anext(events), name=f"sse-anext-{conversation_id}"
        )
        while True:
            done, _ = await asyncio.wait(
                {next_message_task},
                timeout=_SSE_HEARTBEAT_SECONDS,
            )
            if not done:
                yield ": keep-alive\n\n"
                continue

            try:
                event = next_message_task.result()
            except StopAsyncIteration:
                break

            yield f"data: {event.model_dump_json()}\n\n"
            next_message_task = asyncio.create_task(
                anext(events), name=f"sse-anext-{conversation_id}"
            )
    except asyncio.CancelledError:
        logger.info(f"SSE 订阅断开: conversation_id={conversation_id}")
        raise
    finally:
        if next_message_task is not None and not next_message_task.done():
            next_message_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await next_message_task
        await events.aclose()


def _sse_response(
    conversation_id: UUID,
    events: AsyncGenerator[chat_schema.ChatStreamEventPayload],
) -> StreamingResponse:
    """为启动、恢复和重新订阅统一配置 SSE 心跳、清理及响应头。"""
    # 被谁调：api_stream_chat / api_resume_chat / api_subscribe_conversation_run
    #         三个端点各调一次（每条 SSE 连接一次）
    # 参数：
    #   conversation_id: UUID —— 透传给 _stream_run_events 记断连日志
    #   events: AsyncGenerator[chat_schema.ChatStreamEventPayload] —— Run 服务
    #   的事件流（三个端点各自的来源）
    # 返回：
    #   StreamingResponse —— media_type=text/event-stream；
    #   Cache-Control: no-cache + X-Accel-Buffering: no（关掉 Nginx 缓冲，
    #   否则事件被攒成一批，前端看到"卡住很久然后一次刷完"）
    # 怎么做（一行装配）：StreamingResponse 包住 _stream_run_events；
    #   心跳间隔、断连清理都在生成器里，本函数只负责响应头
    #   数据流：events → _stream_run_events → StreamingResponse → 浏览器
    # 例：三个端点共用这一个出口，SSE 行为完全一致
    return StreamingResponse(
        _stream_run_events(conversation_id, events),
        # X-Accel-Buffering: no 关掉 Nginx 的响应缓冲——开着的话事件会被攒成一批，
        # 前端看到的就是“卡住很久然后一次刷完”
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
