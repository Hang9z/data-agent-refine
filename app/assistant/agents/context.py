"""Agent 执行与实时活动协议。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from langchain_core.runnables import RunnableConfig

from app.shared.contracts.analysis import AgentType


@dataclass(frozen=True, slots=True)
class PlannerTurnContext:
    """一次新回合或检查点恢复所用的用户与会话身份。

    frozen + slots：它在请求里被四处传递，任何一层都不该改它。
    恢复一个被中断的 Run 时，这两个值必须和第一次完全相同，否则 thread_id 就变了
    """

    user_id: int
    conversation_id: UUID


@dataclass(frozen=True, slots=True)
class SubagentStatusActivity:
    """一次 Specialist 执行的状态变化。

    delegation_id 就是 Planner 那次 task 工具调用的 id：前端靠它把
    “开始 / 完成”两条事件配对，中间不允许重新生成
    """

    delegation_id: str
    agent_type: AgentType
    status: Literal["running", "completed", "failed", "cancelled"]


def get_thread_id(user_id: int, conversation_id: UUID) -> str:
    """构造全局唯一的 LangGraph 会话线程 ID。

    带上 user_id 是为了让“同一个 conversation_id 属于不同用户”这种脏数据
    也无法串到同一条 checkpoint 线上——隔离靠前缀，不靠上游保证
    """
    # 被谁调：build_planner_config 拼 thread_id 时调用（每次编译图 / 读状态各一次）；
    #         manager.delete_conversation_state 清理 Checkpoint 时也用它反查线程键
    # 参数：
    #   user_id: int —— 用户 ID，来自登录态
    #   conversation_id: UUID —— 会话 ID，来自路由或请求体
    # 返回：
    #   str —— 全局唯一的 LangGraph 线程 ID，形如
    #   "user_7:conversation_2b3c…-d4"，同时作为 checkpoint 的 thread_id
    # 怎么做：一个 f-string 把两个身份拼进前缀；隔离逻辑全在"带上 user_id"
    #         这一件事上，不做任何校验或查询
    # 例：user_id=7, conversation_id=2b3c…-d4 → "user_7:conversation_2b3c…-d4"；
    #     另一个用户传入相同的 conversation_id 也得到不同的线程键
    return f"user_{user_id}:conversation_{conversation_id}"


def build_planner_config(user_id: int, conversation_id: UUID) -> RunnableConfig:
    """创建 Planner 根 namespace 的运行配置。

    configurable 里的四项各有用处：thread_id 决定 checkpoint 存哪，
    checkpoint_ns 为空表示根图（子 Agent 不落 checkpoint），
    后两项是工具和中间件在深层调用里唯一能拿到的业务身份
    """
    # 被谁调：manager._build_planner 把它传给 create_deep_agent 做执行配置；
    #         manager.read_planner_state 用它调 aget_state——每次编译 Planner 图或
    #         读检查点状态各调一次；三个流式接口链路最终都落到这两处
    # 参数：
    #   user_id: int —— 用户 ID，来自登录态 current_user.id
    #   conversation_id: UUID —— 会话 ID，来自路由路径或请求体
    # 返回：
    #   RunnableConfig —— LangGraph 的运行配置字典，configurable 里含四键：
    #   thread_id（checkpoint 存取的线程键）、checkpoint_ns（""=根图）、
    #   user_id / conversation_id（字符串化的业务身份，工具和中间件深层唯一能拿到的）
    # 怎么做（纯装配，不查任何库）：
    #   1. thread_id 交给 get_thread_id 拼前缀
    #   2. checkpoint_ns 固定 ""：Planner 是根图，子 Agent 图不落 checkpoint
    #   3. user_id 原样放 int，conversation_id 转 str——configurable 里的值要能进 JSON
    # 例：user_id=7, conversation_id=2b3c…-d4 → configurable={
    #     "thread_id": "user_7:conversation_2b3c…-d4", "checkpoint_ns": "",
    #     "user_id": 7, "conversation_id": "2b3c…-d4"}
    return RunnableConfig(
        configurable={
            "thread_id": get_thread_id(user_id, conversation_id),
            "checkpoint_ns": "",
            "user_id": user_id,
            "conversation_id": str(conversation_id),
        }
    )
