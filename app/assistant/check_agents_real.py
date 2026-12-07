"""多智能体真机自检：真实模型 + 四份提示词 + DeepSeek 思考回传。

不建容器、不连数据库，只验证模型侧：四份提示词各调一次，看模型对自身职责和
工具的说法是否与 prompt.md 一致；再用一个假工具跑两轮，验证第二轮把上一轮的
reasoning_content 发回去不会报错。
在项目根目录执行：uv run python -m app.assistant.check_agents_real
"""

from typing import Annotated

from langchain.tools import tool
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from loguru import logger

from app.assistant.agents.model_factory import create_configured_model
from app.assistant.agents.resources import SYSTEM_PROMPTS
from app.shared.config.app_config import cfg

# 提示词里会出现的工具名：用来判断模型是否记住了自己的工具边界
_TOOL_NAMES = ("execute_sql", "recall_context", "shell", "read_file", "task")
_ASK = "用一句话说明你的职责，并列出你被允许直接调用的工具名"


@tool
def get_order_count(region: Annotated[str, "区域名称"]) -> int:
    """查询指定区域昨天的订单量。"""
    return 12345


def _mentioned(text: str) -> list[str]:
    """从回答里筛出提到的工具名。"""
    return [name for name in _TOOL_NAMES if name in text]


async def show_prompts() -> None:
    """四份提示词在真实模型下的角色声明。"""
    print("四份提示词（真实模型）：")
    async with create_configured_model(cfg.lm_config.use) as model:
        for role in ("planner", "explorer", "analyst", "reviewer"):
            response = await model.ainvoke(
                [
                    SystemMessage(content=SYSTEM_PROMPTS[role]),
                    HumanMessage(content=_ASK),
                ]
            )
            answer = " ".join(response.text.split())
            print(f"  {role:<8} 提到工具 = {_mentioned(answer)}")
            print(f"  {role:<8} 自述 = {answer[:46]}")


async def show_reasoning_round_trip() -> None:
    """工具调用两轮：第二轮带上第一轮的 reasoning_content。"""
    print("\nDeepSeek 思考回传（真实模型）：")
    async with create_configured_model(cfg.lm_config.use) as model:
        bound = model.bind_tools([get_order_count])
        messages = [
            SystemMessage(content="你是数据助手，查数必须调工具。"),
            HumanMessage(content="查一下华东区昨天的订单量"),
        ]
        first = await bound.ainvoke(messages)
        calls = first.tool_calls
        print(f"  第一轮工具调用 = {[call['name'] for call in calls]}")
        reasoning = first.additional_kwargs.get("reasoning_content", "")
        # 是否返回思考取决于模型与供应商，返回了就顺带验证回传链路
        print(f"  第一轮有思考 = {bool(reasoning)}")
        if reasoning:
            print(f"  思考片段 = {reasoning[:24]!r}")
        if not calls:
            print("  未产生工具调用，跳过第二轮")
            return
        messages.append(first)
        messages.append(
            ToolMessage(content="12345", tool_call_id=calls[0]["id"])
        )
        second = await bound.ainvoke(messages)
        answer = " ".join(second.text.split())
        print(f"  第二轮成功 = {bool(answer)}")
        print(f"  第二轮回答 = {answer[:46]}")


async def main() -> None:
    """两部分依次跑。"""
    logger.remove()
    logger.add(lambda message: None, level="ERROR")
    await show_prompts()
    await show_reasoning_round_trip()


if __name__ == "__main__":
    from app.shared.async_runtime import run_async

    run_async(main())
