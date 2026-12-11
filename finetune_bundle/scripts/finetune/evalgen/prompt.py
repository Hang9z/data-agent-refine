"""SQL 生成提示词构建。

训练数据生成和基线评测共用同一套提示词，保证微调前后模型看到的输入格式完全一致。
任何改动都会同时影响训练分布和评测口径，必须两边同步。
"""

from __future__ import annotations

import json
from typing import Any

# 运行时注入的当前日期，供相对时间表达换算使用。
# 评测集与训练数据都应显式传入，避免依赖模型内部知识。
CURRENT_DATE = "2026-12-11"

SYSTEM_PROMPT = """你是 SQL 生成器，目标数据库是 Apache Doris。

根据用户问题和检索出的元数据上下文，生成一条可执行的只读 SQL。

要求：
- 只输出 SQL 本身，不要解释，不要加多余文字
- 只使用 SELECT 或 WITH，不生成任何写操作
- 只使用上下文里出现过的表和字段
- 字段值必须来自上下文给出的取值，不要编造枚举值
- 拉链表要过滤当前有效版本
- 指标按上下文给出的口径计算，分子分母各自聚合后再运算
- 比率类指标的分母为 0 时返回空值，不要报错
- 不要给结果加 LIMIT，除非问题明确要求 TopN

时间处理：
- 事实表的时间字段统一用 biz_date，按自然日过滤
- 「2026年3月」指整月，写成 biz_date BETWEEN '2026-03-01' AND '2026-03-31'，不要写成单日
- 「2026年Q1」「2026年第一季度」指整季，「2026年」指整年，同样用 BETWEEN 覆盖整个区间
- 相对时间（本月、上个月、近30天）按当前日期换算成绝对区间
- 问题没给时间范围时不要自行添加时间条件

当前日期：{current_date}"""


def system_prompt(current_date: str = CURRENT_DATE) -> str:
    """渲染带当前日期的 system 提示词。"""
    return SYSTEM_PROMPT.format(current_date=current_date)


def render_contexts(contexts: list[dict[str, Any]]) -> str:
    """把多轮召回响应渲染成模型看到的文本。

    与线上工具返回一致：每轮一个 JSON 对象，多轮之间用轮次标记分隔。
    """
    if len(contexts) == 1:
        return json.dumps(contexts[0], ensure_ascii=False)
    parts = []
    for index, context in enumerate(contexts, start=1):
        parts.append(
            f"第 {index} 轮检索结果：\n{json.dumps(context, ensure_ascii=False)}"
        )
    return "\n\n".join(parts)


def build_user_prompt(question: str, contexts: list[dict[str, Any]]) -> str:
    """构建单条样本的 user 消息。"""
    return (
        f"用户问题：{question}\n\n"
        f"检索到的元数据上下文：\n{render_contexts(contexts)}\n\n"
        f"请生成 SQL："
    )


def build_messages(
    question: str,
    contexts: list[dict[str, Any]],
    current_date: str = CURRENT_DATE,
) -> list[dict[str, str]]:
    """构建 chat 格式消息，供 tokenizer 和训练数据共用。"""
    return [
        {"role": "system", "content": system_prompt(current_date)},
        {"role": "user", "content": build_user_prompt(question, contexts)},
    ]
