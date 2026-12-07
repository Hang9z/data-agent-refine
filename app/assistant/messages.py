# 文件：app/assistant/messages.py
"""Assistant 消息转换、产物标记解析、流式分片处理模块
核心职责分成3大块：
1. 普通消息转换：LangChain 消息对象 ↔ 前端定义的消息结构 MessageResponse
2. artifact 产物标记解析：识别 [[DATAAGENT_ARTIFACT:/xxx]]，跳过代码块内标记、校验沙箱文件、正文剔除标记行，生成附件
3. 流式增量解析：处理 AIMessageChunk，区分思考分片/文本分片，输出给前端的 delta 事件
"""

from __future__ import annotations

import mimetypes
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from loguru import logger

from app.assistant.models import chat as chat_schema

if TYPE_CHECKING:
    from app.sandbox import DockerSandboxManager

# 产物标记正则：独占一行，行首最多3空格，路径以/开头
_ARTIFACT_DIRECTIVE_PATTERN = re.compile(
    r"^[ ]{0,3}\[\[DATAAGENT_ARTIFACT:(/[^\r\n]+?)\]\][\t ]*$"
)
# markdown代码围栏正则：识别 ``` / ~~~，围栏内部的标记不解析为附件
_MARKDOWN_FENCE_PATTERN = re.compile(r"^[ ]{0,3}(?P<marker>`{3,}|~{3,})")

# ======================= 模块内调用关系（谁调谁） =======================
# 两个外部入口各拉出一条链，中间共用 reasoning_text：
#
#   run.py / 会话接口
#     │
#     ├─【完整消息链】updates 流：节点跑完，整块到达
#     │    update_messages                从 {"节点名": {..., "messages": [...]}} 抽出完整消息
#     │          │ 生成器，逐条抛
#     │          ▼
#     │    project_messages               run.py:321 一行串联 project_messages(update_messages(...))
#     │          │ 逐条
#     │          ▼
#     │    langchain_message_to_schema    单条 → MessageResponse（role / parts / attachments）
#     │          ├─→ reasoning_text                  取思考文本（thinking part）
#     │          └─→ _resolve_artifacts              仅 task结果 / 最终回答才走：校验产物
#     │                   ├─→ _transform_artifact_directives   第一遍：只收集路径，不删
#     │                   └─→ files.resolve_artifacts           沙箱整批校验（越界 / 存在性）
#     │          回到 to_schema：校验通过后对同一文本再调一次
#     │                   _transform_artifact_directives(text, accepted_paths)  第二遍：删标记行
#     │
#     └─【流式碎片链】messages 流：逐帧到达
#          MessageDeltaParser.parse      每个 chunk → ("thinking"/"text", MessageDelta)
#                └─→ reasoning_text
#
# 独立入口（不属于上面两条链）：
#     schema_to_human_message   用户消息 → HumanMessage，run_agent_turn 每轮新消息调一次
# ========================================================================


# ====================== 1、用户消息入口：前端请求 → LangChain HumanMessage ======================
def schema_to_human_message(
    message: chat_schema.UserMessageRequest,
) -> HumanMessage:
    """
    功能：前端用户消息模型，转为LangGraph接收的HumanMessage
    【调用方】 每一轮新用户消息调用一次；恢复会话不调用
    参数：message 前端提交的用户消息，内部parts是文本块列表
    返回：HumanMessage
    额外：additional_kwargs写入received_at，UTC时间串，作为模型判断时间的锚点，不污染用户输入
    """
    # Pydantic模型转普通字典，组装LangChain支持的多模态content数组
    content_parts: list[str | dict[Any, Any]] = [part.model_dump() for part in message.parts]

    return HumanMessage(
        id=str(uuid.uuid4()),
        content=content_parts,
        additional_kwargs={"received_at": datetime.now(UTC).isoformat()},
    )


# ====================== 2、批量消息投影：批量转成前端消息结构 ======================
async def project_messages(
    messages: Iterable[object],
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> list[chat_schema.MessageResponse]:
    """
    功能：批量转换消息列表，过滤无效消息，输出前端可渲染的消息数组
    【调用方】两处：
        1. list_messages 会话打开加载历史消息
        2. run_agent_turn，流式更新时传入update_messages产出的消息
    参数：
        messages：消息迭代器，LangGraph状态里的原始消息，会混非消息对象
        files：沙箱管理器，用来校验产物文件路径
        user_id、conversation_id：会话ID，定位沙箱会话目录
    返回：MessageResponse列表，顺序和输入保持一致，转换失败直接丢弃
    """
    return [
        schema
        for message in messages
        if isinstance(message, BaseMessage)
        and (
            schema := await langchain_message_to_schema(
                message, files, user_id, conversation_id
            )
        )
        is not None
    ]


# ====================== 3、单条消息转换核心：LangChain消息 → 前端MessageResponse ======================
async def langchain_message_to_schema(
    message: BaseMessage,
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> chat_schema.MessageResponse | None:
    """
    功能：单条LangChain消息转换成前端消息结构，同时处理产物标记
    【调用方】本文件 project_messages，循环每条消息调用一次
    参数：
        message：LangChain标准消息（Human/AIMessage/ToolMessage/SystemMessage）
        files：沙箱实例，校验标记里的文件路径
        user_id、conversation_id：会话归属
    返回：MessageResponse / None，不识别的消息返回None
    触发附件解析的条件（只有两类才扫描标记）：
        ① name="task" 的ToolMessage（子任务返回的文本）
        ② AIMessage、无tool_calls、finish_reason in {None, "stop"}（模型最终回答）
    """
    # 分支1：工具返回消息 ToolMessage
    if isinstance(message, ToolMessage):
        #注意: 调用tool是AIMessage, ToolMessage固定就是结果! 而且只有一个Part (ToolResultPart)
        """
        ToolMessage(
            id="msg-003",
            tool_call_id="call-001",             # ← 跟上面配对
            name="python_run",
            content="执行结果...",
        )
        """
        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role="tool",  # 固定值
            parts=[
                chat_schema.ToolResultPart(
                    type="tool_result",  # 固定值
                    tool_call_id=message.tool_call_id,
                    name=message.name or "",
                    content=str(message.content),
                )
            ],
        )

    # 分支2：AI消息 / 用户消息 / 系统消息
    else:
        # 预先声明role变量类型，给类型检查器识别 [明确role -> 就可以明确parts类型]
        role: chat_schema.MessageRole
        if isinstance(message, AIMessage):
            role = "assistant"
        elif isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            role = "system"
        else:
            # 不认识的消息类型，直接返回None丢弃
            # 例：LangGraph 内部的 SummarizationMessage 之类的框架私有消息，
            #     前端不认识也不需要 → None，project_messages 那层就把它滤掉了
            return None

        # 初始化消息片段列表：优先放文本内容
        # 走到这段的消息	text	thinking	tool_calls
        # HumanMessage	 有	     无	         无
        # SystemMessage	 有	     无	         无
        # AIMessage	     有	    可能有	    可能有
        # ToolMessage 在分支 1 已经单独返回了，能走到这几行代码的只剩三种消息——AIMessage、HumanMessage、SystemMessage。这三种都有 message.text
        parts: list[chat_schema.MessagePart] = (
            [chat_schema.TextContent(type="text", text=message.text)]
            if message.text
            else []
        )

        # 如果是AI消息，额外追加思考内容、工具调用片段
        if isinstance(message, AIMessage):
            # 提取模型的思考内容，插到片段最前面，前端单独渲染思考块
            # 为啥插最前：前端按数组顺序渲染，对话观感应该是 思考→正文→工具调用
            # 例：additional_kwargs={"reasoning_content":"先过滤有效订单，再分组统计"}
            #   → parts 变成 [ThinkingContent(text="先过滤…"), TextContent(text="复购率…")]
            if reasoning := reasoning_text(message):
                parts.insert(
                    0,
                    chat_schema.ThinkingContent(
                        type="thinking",
                        text=reasoning,
                        status="complete",
                    ),
                )
            # 遍历所有工具调用，追加ToolCallPart片段
            # 例：tool_calls=[{"id":"call-001","name":"python_run","args":{"code":"df..."}}]
            #   → parts 追加 {type:"tool_call", tool_call_id:"call-001",
            #                 name:"python_run", args:{"code":"df..."}}
            # args 原样透传不校验：校验发生在工具内部，投影层只如实转述“模型想调什么”
            parts.extend(
                chat_schema.ToolCallPart(
                    type="tool_call",
                    tool_call_id=tool_call.get("id") or "",
                    name=tool_call.get("name") or "",
                    args=cast(dict[str, object], tool_call.get("args", {})),
                )
                for tool_call in message.tool_calls
            )

        # 组装最终对外的消息结构
        # 例：finish_reason 取值——"stop"正常结束 / "tool_calls"要调工具 /
        #     "length"被截断 / Provider 没给就是 None
        schema = chat_schema.MessageResponse(
            message_id=message.id,
            role=role,
            parts=parts,
            finish_reason=message.response_metadata.get("finish_reason"),
        )

    # --------------------------
    # 闸门：这条消息有没有资格触发产物扫描
    # 全库只有两类消息可能带真产物指令，其余一律不扫：
    # ① task 工具结果：Planner 把活派给 Specialist，名为 "task" 的工具把它的最后一段
    #    文本回填成 ToolMessage——报表文件就是从这条路径交付的
    # ② 模型的最终回答：不再调工具（话已说完）+ finish_reason 是 stop 或 None（正常结束）
    # 为什么中间消息不扫：
    #   - 带 tool_calls 的 AI 消息只是"我要调工具"，文件还没生成
    #   - finish_reason="length" 是被截断，正文末尾可能是半条指令（[[DATAAGENT_ARTIF:/out），
    #     解析出来只能是无效路径
    # 为什么这里直接 return：往下走要过沙箱校验（Docker IO），大多数消息（用户消息、
    # python_run 结果、中间 AI 消息）在这里就返回，全程不碰沙箱
    # --------------------------
    is_task_result = (
        isinstance(message, ToolMessage)
        and message.name == "task"
        and isinstance(message.content, str)
    )
    is_final_answer = (
        isinstance(message, AIMessage)
        and not message.tool_calls
        and schema.finish_reason in {None, "stop"}
    )
    # 不满足上面两个条件，不需要解析附件，直接返回消息
    # 例：普通的 ToolMessage(name="python_run") 和用户消息在这里就返回了，
    #     全程不碰沙箱——绝大多数消息走的是这条最短路径
    if not is_task_result and not is_final_answer:
        return schema

    # 取出待扫描标记的原始文本
    # 例：task 结果 → texts=["图表已生成\n[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/result.csv]]"]（整段 content）
    #     最终回答 → texts=["分析完成，报表如下：", "[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]"]
    #               （按 TextContent 逐段取，一段一个元素）
    # 取出待扫描标记的原始文本，统一成“多个字符串”
    if is_task_result:
        """
        ToolMessage(
            name="task",
            content="图表已生成，明细见附件。\n[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/result.csv]]",
        )
        # → texts = ["图表已生成，明细见附件。\n[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/result.csv]]"]
        #            ↑ 一个元素，里面是完整多行文本
        """
        # task 结果：content 是一整段多行文本（上面条件已判过是 str）
        assert isinstance(message.content, str)
        texts = [message.content]
    else:
        # 最终回答：按 TextContent 逐段取，跳过 thinking / tool_call
        """
        schema.parts = [
            ThinkingContent(text="先确认口径…"),      # 跳过：不是正文
            TextContent(text="分析完成，报表如下："),   # → 取
            TextContent(text="[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]"),  # → 取
        ]
        """
        texts = [
            part.text
            for part in schema.parts
            if isinstance(part, chat_schema.TextContent)
        ]

    # 校验 texts 里的产物路径：过沙箱确认文件存在且可下载，通过的生成附件
    # 参数：texts 待扫描文本；files 沙箱门面；user_id / conversation_id 定位会话工作目录
    # 返回：(accepted_paths, attachments)
    #   accepted_paths —— 校验通过的指令原文路径（沙箱绝对路径）
    #   attachments    —— Attachment{f_path=会话相对路径, media_type}，同一文件多次引用只出一个
    accepted_paths, attachments = await _resolve_artifacts(
        texts, files, user_id, conversation_id
    )
    # 没有合法产物，直接返回原消息
    # 例：所有路径都无效 → attachments=[]，正文的标记一行不删，
    #     用户能看到“模型想交付 /data/6f1d1f11-…/output/typo.csv 但没成功”
    if not accepted_paths:
        return schema

    # 把校验通过的附件挂到消息上，给前端展示下载
    schema.attachments = attachments

    # 从正文里删掉已经校验通过的产物标记行，前端只看干净文本，不展示标记指令
    # 为啥删：路径已经变成下载按钮了，正文再留一行 [[DATAAGENT_ARTIFACT:...]] 很丑
    # 例：删前 content="图表已生成\n[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/result.csv]]"
    #     删后 content="图表已生成\n"——只有 accepted_paths 里的被删，
    #     代码块里的同名示例和无效标记都原样保留
    if is_task_result:
        for part in schema.parts:
            if isinstance(part, chat_schema.ToolResultPart):
                part.content = _transform_artifact_directives(
                    part.content, accepted_paths
                )[0]
    if is_final_answer:
        for part in schema.parts:
            if isinstance(part, chat_schema.TextContent):
                part.text = _transform_artifact_directives(part.text, accepted_paths)[0]
        # 清理空文本块：标记全部删掉之后文本为空，这个part就没必要保留
        # 为啥要清：一条“只发文件不说话”的回答（正文就一行标记），
        # 删完指令后 text=""，不清理的话前端会渲染一个空气泡
        # 例：parts 原来是 [TextContent(text=""), ThinkingContent(...), ToolCallPart(...)]
        #   → 只剩 ThinkingContent 和 ToolCallPart，TextContent 被滤掉
        schema.parts = [
            part
            for part in schema.parts
            if not isinstance(part, chat_schema.TextContent) or part.text
        ]

    return schema



# ====================== 4、流式增量结构定义 ======================
class MessageDelta(TypedDict):
    """流式推给前端的增量事件结构
    message_id：归属消息id
    delta：新增文本片段
    reset：True=新建一块渲染；False=追加内容
    """
    message_id: str
    delta: str
    reset: bool


# ====================== 5、流式分片解析器：处理AIMessageChunk，产出delta事件 ======================
class MessageDeltaParser:
    """
    LangGraph stream_mode="messages" 每帧给一小片文字（AIMessageChunk）， 流式返回结果!
    这个类把碎片(流式结果)翻译成前端能直接渲染的增量事件。
    reset 的作用：同一消息同一类型的第一帧 → True（前端新建气泡），
    之后 → False（往气泡里追加）。
    【被谁调】run_agent_turn（services/run.py:274），每个回合 new 一个，
    随回合结束丢弃——所以 _seen 只管本回合，不会跨回合残留。
    """
    def __init__(self) -> None:
        # 记录已经推送过的(类型,消息id)，用来判断reset
        # 记录已发过第一帧的 (类型, 消息ID)
        # 例：{("text", "run-abc123"), ("thinking", "run-abc123")}
        self._seen: set[tuple[str, str]] = set()

    def parse(self, data: object) -> Iterator[tuple[Literal["thinking", "text"], MessageDelta]]:
        """过滤出模型增量；同一消息同一类型第一次 reset=True，之后 False。"""
        if not isinstance(data, tuple) or len(data) != 2:
            return
        # data 实际长这样：
        # data = (AIMessageChunk(content="今天天气", id="run-abc123"),
        #         {"langgraph_step": 3, "langgraph_node": "model", ...})
        # metadata 是来源信息，这里不用 → 接住丢掉
        message, _metadata = data
        if not isinstance(message, AIMessageChunk) or message.id is None:
            return
        message_id = str(message.id)  # "run-abc123"
        # 一个 chunk 可能同时带两路内容（DeepSeek-R1：一帧里既有思考又有正文）
        # reasoning_text(message) → "用户问的是GMV，应该按天聚合..."（思考分片，可能 None）
        # message.text             → "好的，我来查询"（正文分片，可能空串）
        parts: tuple[tuple[Literal["thinking", "text"], str | None], ...] = (
            ("thinking", reasoning_text(message)),
            ("text", message.text),
        )
        for kind, text in parts:
            if not text:
                continue  # 这帧该路没内容 → 不发事件，前端不会收到空帧
            key = (kind, message_id)        # 例：("text", "run-abc123")
            reset = key not in self._seen   # 第一次不在 _seen → True；之后 → False
            self._seen.add(key)
            yield kind, MessageDelta(
                message_id=message_id,  # "run-abc123"，前端按它找气泡
                delta=text,             # "好的，我来查询"，追加的文字
                reset=reset,            # True=清空重建气泡 / False=往后追加
            )


# ====================== 6、从updates流提取完整AI/工具消息 ======================

def update_messages(data: object) -> Iterator[AIMessage | ToolMessage]:
    """
    【干啥的】LangGraph stream_mode="updates" 在每个节点跑完后发：
    {节点名: 该节点写入的状态补丁}。只关心两类完整消息：
      - model 节点 → 完整 AIMessage（一段完整回复，或带 tool_calls 的工具调用决定）
      - tools 节点 → 完整 ToolMessage（工具执行结果）
    parse 的碎片只管打字机效果，这些完整消息才是要入库的"事实"。
    【被谁调】services/run.py:322 run_agent_turn，作为 project_messages 的入参，
    每个 updates 分片调一次。
    """
    if not isinstance(data, Mapping):
        return
    # data 实际长这样（多节点并行时一个分片里可能同时出现多个键）：
    # {"model": {"messages": [AIMessage(content="好的", tool_calls=[...])]},
    #  "middleware_x": {"retries": 1}}           ← 状态补丁，不要
    # 或只有 tools 跑完时：
    # {"tools": {"messages": [ToolMessage(content='{"rows": ...}', tool_call_id="call_1")]}}
    for node in ("model", "tools"):
        update = data.get(node)
        # update = {"messages": [AIMessage/ToolMessage, ...]}
        messages = update.get("messages") if isinstance(update, Mapping) else None
        if isinstance(messages, list):
            # 再挡一道类型：节点可能往 messages 里塞别的（防御性写法）
            yield from (m for m in messages if isinstance(m, AIMessage | ToolMessage))

# ====================== 7、统一读取思考文本，兼容两种模型返回格式 ======================
def reasoning_text(message: BaseMessage) -> str | None:
    """
    功能：提取模型思考内容，兼容两种格式
    【调用方】两处：
        1. 本文件 langchain_message_to_schema，每条AI消息转换时调用
        2. 本文件 MessageDeltaParser.parse，每个流式chunk分片调用
    1. additional_kwargs["reasoning_content"]：DeepSeek这类推理接口
    2. content_blocks 里面 type="reasoning" 的块：LangChain新标准多模态块
    返回：思考文本，无思考返回None
    """
    # 思考方式返回1: DeepSeek 这类 OpenAI 兼容接口。它在响应 JSON 里多返回一个字段
    """
    AIMessage(
        content="复购率 32.5%",
        additional_kwargs={"reasoning_content": "先过滤有效订单，再分组统计"},
    )
    """

    if isinstance(reasoning := message.additional_kwargs.get("reasoning_content"), str):
        return reasoning or None

    # 思考方式返回2: LangChain 新标准多模态块。它在响应 JSON 里多返回一个字段
    """
    AIMessage(
        content=[
            {"type": "reasoning", "reasoning": "先确认复购率口径"},
            {"type": "text", "text": "复购率 32.5%"},
        ],
    )
    
    m1（纯文本）:
      content        = "复购率 32.5%"        ← 是一个字符串
      content_blocks = [{"type": "text", "text": "复购率 32.5%"}]   ← 包成块了  永远是 list[dict]，每个 dict 都有 type
    
    m2（块列表）:
      content        = [{"type":"reasoning",...}, {"type":"text",...}]
      content_blocks = 一模一样     永远是 list[dict]，每个 dict 都有 type
    
    """
    return (
        "".join(
            text
            for block in message.content_blocks
            if block.get("type") == "reasoning"
            and isinstance(text := block.get("reasoning"), str)
        )
        or None
    )


# ====================== 8、文本扫描状态机：识别围栏、收集/删除产物标记 ======================
def _transform_artifact_directives(
    text: str,
    removable_paths: set[str] | None = None,
) -> tuple[str, list[str]]:
    """
    功能：逐行扫描文本，用状态机跟踪markdown代码围栏
    【调用方】两处：
        1. 本文件 langchain_message_to_schema，对正文/tool结果做标记剥离
        2. 本文件 _resolve_artifacts，只收集路径、不删除
    1. 围栏内：标记直接忽略，原样保留
    2. 围栏外：匹配产物标记，收集路径
    参数：removable_paths=None 只收集路径，不删除；传入集合，命中的标记行删掉
    返回：(处理后的文本, 全部扫描到的标记路径列表)
    """
    paths: list[str] = []  # 收集到的所有指令路径（调用方要用，不管删不删都记）
    output: list[str] = []  # 要写回的行，最后 join 成新正文
    fence_character: str | None = None  # 当前所在代码块用的符号（` 或 ~）；None = 在正文区
    fence_length = 0  # 开栅栏用了几个符号（``` 是 3 个）

    # keepends=True：每行末尾保留 \n，最后原样拼回不丢换行
    for line in text.splitlines(keepends=True):
        # 剥掉行尾换行再匹配，免得干扰 $ 行尾锚点和 fullmatch
        content = line.rstrip("\r\n")

        # ═══ 第一关：这行是不是围栏行（``` 或 ~~~ 开头）═══
        fence_match = _MARKDOWN_FENCE_PATTERN.match(content)
        if fence_match is not None:
            marker = fence_match.group("marker")  # 比如 "```"，或嵌套用的 "~~~~~"
            if fence_character is None:
                # 正文区遇到围栏 = 开栅栏：记下符号和个数，进代码区
                fence_character, fence_length = marker[0], len(marker)
            elif (
                    marker[0] == fence_character  # 闭栅栏必须同符号（``` 开的不能用 ~ 闭）
                    and len(marker) >= fence_length  # 且连数不少于开栅栏（CommonMark：`````` 开的块里 ``` 不算闭）
                    and not content[fence_match.end():].strip()  # 行尾没别的内容
            ):
                fence_character = None  # 三个条件都满足 = 闭栅栏，回正文区
            output.append(line)  # 围栏行本身原样保留（开、闭都一样）
            continue  # 围栏行不参与指令识别，直接下一行

        # ═══ 第二关：只有不在代码块里，才试指令 ═══
        if fence_character is None:
            # content = "  [[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]  "   # 行首2空格+行尾2空格
            directive_match = _ARTIFACT_DIRECTIVE_PATTERN.fullmatch(content)
            if directive_match is not None:
                # m.group(0)   # "[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]"   ← 整个匹配到的内容
                # m.group(1)   # "/data/6f1d1f11-…/output/gmv.csv"                          ← 第 1 个括号里的内容
                # m.start()    # 0（匹配起点在原字符串的位置）
                # m.end()      # 37
                path = directive_match.group(1)  # 捕获组 1 = 路径，如 /data/6f1d1f11-…/output/gmv.csv
                paths.append(path)  # 先记下：校验阶段要用完整清单
                # removable_paths=None → 只收集不删（校验阶段的用法）
                # 传了集合 → 路径校验通过，这一行不写进 output = 从正文里删掉
                if removable_paths is not None and path in removable_paths:
                    continue  # 注意：跳过了下面的 output.append
        # 走到这里才写回：普通正文、代码块内的行、校验没通过的指令行
        output.append(line)

    return "".join(output), paths


# ====================== 9、沙箱路径校验：验证标记里的文件是否合法 ======================
async def _resolve_artifacts(
    texts: Iterable[str],
    files: DockerSandboxManager,
    user_id: int,
    conversation_id: UUID,
) -> tuple[set[str], list[chat_schema.Attachment]]:
    """
    功能：批量校验产物路径，过沙箱确认文件存在且可下载，通过的生成附件
    【调用方】本文件 langchain_message_to_schema，只有 task 结果 / 最终回答才走到这
    返回：(accepted_paths, attachments)
        accepted_paths —— 校验通过的"指令原文路径"（沙箱绝对路径），给删指令当白名单
        attachments    —— Attachment{f_path=会话相对路径, media_type}，给前端下载按钮
    """
    # ── 路径形式对照：全程一个文件只换一次形态（标准数据示例）────────────
    # 本篇示例统一用 conversation_id=6f1d1f11-8f2a-4a5e-9d31-1c0d3b7b7a11，
    # 太长，示例里写成 6f1d1f11-…（真实路径里是完整 UUID）。
    #   ① 指令原文路径 = 沙箱绝对路径（Agent 写在正文里，只在后端内部流转）
    #      正文行：[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]
    #      变量：directive_path = "/data/6f1d1f11-…/output/gmv.csv"
    #      形状：/ 开头，第 2 段是 conversation_id
    #   ② 会话相对路径 = conversation_relative_path 剪掉 /data/{conversation_id} 前缀
    #      变量：relative_path = "output/gmv.csv"
    #      形状：不带 / 开头
    #   ③ 出后端的形态只有 ②：Attachment.f_path 和下载接口参数都用它
    #      Attachment：{"f_path": "output/gmv.csv", "media_type": "text/csv"}
    #      下载：GET /chat/get?conversation_id=…&f_path=output/gmv.csv
    # 反例："/output/gmv.csv"（半截绝对路径）、"output/gmv.csv"（裸相对路径）都过不了
    # 校验——conversation_relative_path 要求路径必须落在 /data/{conversation_id} 之下。
    # 第 1 步：收集所有指令路径（两层 for：每段文本 → 每条指令）
    # _transform_artifact_directives 返回 (改写后文本, 路径列表)，这里只要 [1] 路径
    # 例：texts=["分析完成\n[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/gmv.csv]]",
    #            "[[DATAAGENT_ARTIFACT:/data/6f1d1f11-…/output/typo.csv]]"]
    #   → 依次产出 "/data/6f1d1f11-…/output/gmv.csv"、"/data/6f1d1f11-…/output/typo.csv"
    candidate_paths = [
        path for text in texts for path in _transform_artifact_directives(text)[1]
    ]
    # 同一条指令在正文里出现多次只问一次：一条回答引用几十个文件时，
    # 去重比什么都省事，而且保持出现顺序（dict 的键顺序）
    unique_paths = list(dict.fromkeys(candidate_paths))
    if not unique_paths:
        return set(), []
    # 第 2 步：整批问一次沙箱
    # 逐个问的话，每个路径都要一趟"Redis 租约 + 容器查询 + 归档探测"（几百毫秒），
    # 43 个产物就是 20 秒以上；合起来问只多一次目录扫描，
    # 内部先把整个工作区扫成一张表，后面每个路径都是内存查表
    try:
        resolved = await files.resolve_artifacts(
            user_id, conversation_id, unique_paths
        )
    except Exception:  # noqa: BLE001
        # 一次 IO 失败不该让整条回答投影失败：整批当无效，正文的指令行原样留着
        # logger.exception 会带完整堆栈（warning 不会），排查沙箱回收问题靠它
        logger.exception(
            f"检查最终产物指令文件失败: conversation_id={conversation_id}"
        )
        resolved = dict.fromkeys(unique_paths)
    # 第 3 步：两个容器，两种去重键
    # accepted_paths 用"指令原文"去重 —— 后面删指令时拿它当白名单
    accepted_paths: set[str] = set()
    # attachments 用"沙箱返回的相对路径"去重 —— 同一个文件只出一个下载按钮
    attachments: dict[str, chat_schema.Attachment] = {}
    for directive_path in unique_paths:
        relative_path = resolved.get(directive_path)
        if relative_path is None:
            # None = 业务上的"不合法"（预期内的失败，没有堆栈，记 warning 就够）
            # 例：/data/6f1d1f11-…/output/typo.csv 是模型编的 → 记 warning，不进附件也不进白名单
            #    （白名单里没有它 → 后面删指令时这行留在正文，用户能看到"交付失败"）
            logger.warning(
                "最终产物指令无效或文件不可下载: "
                f"conversation_id={conversation_id}, path={directive_path!r}"
            )
            continue
        # 第 4 步：校验通过，两个容器各记一笔（注意两个路径形式不同！）
        # accepted_paths 存原文绝对路径 "/data/6f1d1f11-…/output/gmv.csv" —— 要跟指令原文比对
        # attachments 存相对路径 "output/gmv.csv" —— 前端拼下载 URL，
        #   绝对路径带 conversation_id，泄露给前端等于泄露沙箱存储布局
        # media_type 按扩展名猜：.csv→"text/csv"；猜不出来是 None（定义允许 str|None）
        accepted_paths.add(directive_path)
        attachments[relative_path] = chat_schema.Attachment(
            f_path=relative_path,
            media_type=mimetypes.guess_type(relative_path)[0],
        )
    # 第 5 步：dict 是为了去重（键唯一），对外要数组（JSON/前端按序渲染）
    # values() 保持插入顺序 = 指令在正文里出现的顺序
    # 例：两处引用同一文件 → dict 1 项 → 返回长度 1；两个不同文件 → 长度 2
    return accepted_paths, list(attachments.values())
