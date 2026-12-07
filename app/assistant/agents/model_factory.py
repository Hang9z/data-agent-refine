"""Chat Completions 模型构建与 DeepSeek 思考内容回传。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage
from langchain_deepseek import ChatDeepSeek
from langchain_openai import ChatOpenAI

from app.shared.config import app_config

_REQUEST_TIMEOUT_SECONDS = 30


class DataAgentDeepSeek(ChatDeepSeek):
    """工具调用后将思考内容随历史消息回传给 DeepSeek。

    为什么需要子类：DeepSeek 的推理模型在多轮工具调用里，要求把上一轮的
    reasoning_content 一起发回去，否则会报错或质量下降。LangChain 的
    ChatDeepSeek 默认只发 content，这里在请求体上补一次
    """

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # 被谁调：ChatDeepSeek 基类在每次发起 Chat Completions 请求时调用——
        #         一轮对话里 Planner / Specialist 每次调模型各一次，多轮工具调用就是多次
        # 参数：
        #   input_: LanguageModelInput —— LangChain 消息列表或可转换输入，来自图运行时
        #   传进来的历史消息（含上一轮 AIMessage）
        #   stop: list[str] | None —— 停止词，通常为 None
        #   **kwargs —— 基类透传的其余请求参数
        # 返回：
        #   dict[str, Any] —— Chat Completions 请求体；AI 消息条目上多了
        #   reasoning_content 键（DeepSeek 协议要求）
        # 怎么做（三步，全在父类产物上补字段）：
        #   1. self._convert_input(input_) 把入参统一转成消息列表
        #   2. super()._get_request_payload(...) 让父类先组装默认请求体
        #   3. zip(messages, payload["messages"], strict=True) 把消息列表和请求体条目
        #      一一对齐；是 AIMessage 就把 additional_kwargs["reasoning_content"]
        #      （缺省 ""）写进对应条目，最后返回 payload
        # 例：第二轮请求里第 3 条是 AIMessage，reasoning_content="先查订单表"
        #     → payload["messages"][2]["reasoning_content"] = "先查订单表"
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        # strict=True：转换后的消息数与请求体里的条目数必须一致，
        # 不一致说明 langchain 改了组装逻辑，宁可在这里炸掉也不静默错位
        for message, item in zip(messages, payload["messages"], strict=True):
            if isinstance(message, AIMessage):
                item["reasoning_content"] = message.additional_kwargs.get(
                    "reasoning_content", ""
                )
        return payload


@asynccontextmanager
async def create_configured_model(model_name: str) -> AsyncGenerator[BaseChatModel]:
    """创建并持有聊天模型客户端，退出时关闭异步 httpx 客户端。

    用 asynccontextmanager 而不是直接返回模型对象：异步客户端要显式关闭，
    交给 with 块管比让人记住关更可靠
    """
    # 被谁调：manager.init 为每个去重后的模型名各调一次（进程生命周期内一次）；
    #         title.generate_and_update 生成标题时也临时开一个
    # 参数：
    #   model_name: str —— 模型配置名，来自 cfg.lm_config.use 或
    #   cfg.agent.specialists[角色].model（"default" 已在 manager.__init__ 解析掉）
    # 返回：
    #   AsyncGenerator[BaseChatModel] —— asynccontextmanager，with 块内拿到
    #   配好的聊天模型实例；退出 with 块时异步 httpx 客户端关闭
    # 怎么做（配置装配 → 建异步客户端 → yield）：
    #   1. 按 model_name 查 cfg.lm_config.models，取不到抛 ValueError（早失败）
    #   2. 拼 model_kwargs：params 展开 + model / base_url / api_key / profile，
    #      再加 max_retries=0（重试由上层 Run 管）和 streaming=True
    #   3. provider 是 deepseek 才用 DataAgentDeepSeek 子类，其余用 ChatOpenAI
    #   4. 只建一个异步 httpx 客户端（30 秒超时、跟随重定向）——全项目模型
    #      调用全是 astream / ainvoke，同步客户端永远用不上，直接删掉
    #   数据流：app_config 读配置 → model_kwargs → model_class(**model_kwargs)
    #   → yield 给 manager.init 的 enter_async_context
    # 例：model_provider="deepseek" 才走子类——reasoning_content 是它的协议细节
    try:
        model_cfg = app_config.cfg.lm_config.models[model_name]
    except KeyError as exc:
        raise ValueError(f"未知的语言模型配置: {model_name}") from exc
    model_kwargs = {
        **model_cfg.params,
        "model": model_cfg.model,
        "base_url": model_cfg.base_url,
        "api_key": model_cfg.api_key.get_secret_value(),
        "profile": model_cfg.profile.model_dump(),
        # max_retries=0：重试策略由上层决定（03_12 的 Run 会整体重来），
        # SDK 内部再重试三次会把一次失败拖成十几秒，用户以为卡死了
        "max_retries": 0,
        "streaming": True,
    }
    # 只有 deepseek 走子类，其他 Provider 用 ChatOpenAI：
    # reasoning_content 回传是 DeepSeek 的协议细节，别家不认这个字段
    model_class = (
        DataAgentDeepSeek if model_cfg.model_provider == "deepseek" else ChatOpenAI
    )
    async with httpx.AsyncClient(
        timeout=_REQUEST_TIMEOUT_SECONDS, follow_redirects=True
    ) as http_async_client:
        yield model_class(
            **model_kwargs,
            http_async_client=http_async_client,
            timeout=_REQUEST_TIMEOUT_SECONDS,
            use_responses_api=False,
        )
