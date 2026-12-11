"""生成微调训练数据。

与评测集共用同一套提示词和召回链路，保证训练分布与评测口径一致。
按基线暴露的失败模式配比采样，每条样本的标准 SQL 都在 Doris 上验证可执行。

用法：
  python build_train_set.py --eval-set <评测集 jsonl> --output <jsonl> --target 800
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evalgen.catalog import load_catalog
from evalgen.config import (
    load_doris_config,
    load_embedding_config,
    load_es_config,
    load_meta_config,
)
from evalgen.executor import DorisExecutor
from evalgen.prompt import build_messages
from evalgen.recall import RecallService
from evalgen.train_templates import DIMENSIONS, METRICS, Metric

logger = logging.getLogger("build_train_set")


@dataclass(frozen=True)
class Period:
    label: str
    start: str
    end: str
    end_excl: str


def _period(label: str, start: str, end: str) -> Period:
    """end_excl 是 end 的次日，用于半开区间比较。"""
    import datetime

    end_date = datetime.date.fromisoformat(end)
    return Period(
        label=label,
        start=start,
        end=end,
        end_excl=(end_date + datetime.timedelta(days=1)).isoformat(),
    )


PERIODS: list[Period] = [
    _period("2026年1月", "2026-01-01", "2026-01-31"),
    _period("2026年2月", "2026-02-01", "2026-02-28"),
    _period("2026年3月", "2026-03-01", "2026-03-31"),
    _period("2026年4月", "2026-04-01", "2026-04-30"),
    _period("2026年5月", "2026-05-01", "2026-05-31"),
    _period("2026年6月", "2026-06-01", "2026-06-30"),
    _period("2026年7月", "2026-07-01", "2026-07-31"),
    _period("2026年8月", "2026-08-01", "2026-08-31"),
    _period("2026年第一季度", "2026-01-01", "2026-03-31"),
    _period("2026年第二季度", "2026-04-01", "2026-06-30"),
    _period("2026年上半年", "2026-01-01", "2026-06-30"),
    _period("2026年全年", "2026-01-01", "2026-08-31"),
]

PLAIN_PHRASINGS = [
    "{period}的{metric}是多少？",
    "{period}{metric}是多少",
    "帮我算一下{period}的{metric}",
    "查一下{period}的{metric}",
    "{period}{metric}的数据",
]

DIM_PHRASINGS = [
    "{period}{dim}的{metric}分别是多少？",
    "帮我看下{period}{dim}的{metric}",
    "{period}{dim}{metric}对比",
]

NO_TIME_PHRASINGS = [
    "当前{metric}是多少？",
    "帮我查一下现在的{metric}",
    "{metric}是多少",
]


def render_sql(template: str, period: Period, dim: dict[str, str] | None) -> str:
    """把占位符填成最终 SQL。"""
    time_aliased = f"o.biz_date BETWEEN '{period.start}' AND '{period.end}'"
    time_raw = f"biz_date BETWEEN '{period.start}' AND '{period.end}'"
    sql = template.format(
        TIME=time_aliased,
        TIME_RAW=time_raw,
        START=period.start,
        END=period.end,
        END_EXCL=period.end_excl,
        DIM_SELECT=dim["select"] if dim else "",
        DIM_JOIN=dim["join"] if dim else "",
        DIM_WHERE=("AND " + dim["where"]) if dim and dim["where"] else "",
        DIM_GROUP=dim["group"] if dim else "",
    )
    return " ".join(sql.split())


def build_question(metric: Metric, period: Period | None, dim_name: str | None) -> str:
    """按句式模板生成自然语言问题。"""
    if period is None:
        return random.choice(NO_TIME_PHRASINGS).format(metric=metric.name)
    if dim_name is None:
        return random.choice(PLAIN_PHRASINGS).format(
            period=period.label, metric=metric.name
        )
    return random.choice(DIM_PHRASINGS).format(
        period=period.label, dim=DIMENSIONS[dim_name]["question"], metric=metric.name
    )


def enumerate_candidates() -> list[tuple[Metric, Period | None, str | None]]:
    """枚举全部 (指标, 时间, 维度) 组合。

    模板里带时间占位符的指标绑定时间周期；快照类指标（如在售SKU数）不绑时间。
    """
    candidates: list[tuple[Metric, Period | None, str | None]] = []
    for metric in METRICS:
        time_bound = any(
            token in metric.plain_sql for token in ("{TIME}", "{START}", "{END}")
        )
        periods: list[Period | None] = list(PERIODS) if time_bound else [None]
        for period in periods:
            candidates.append((metric, period, None))
            if metric.dim_sql and metric.dims:
                for dim_name in metric.dims:
                    candidates.append((metric, period, dim_name))
    return candidates


def main() -> int:
    parser = argparse.ArgumentParser(description="生成微调训练数据")
    parser.add_argument("--eval-set", required=True, help="评测集 jsonl，用于去重")
    parser.add_argument("--output", required=True, help="输出 jsonl")
    parser.add_argument("--report", default="", help="校验报告 json")
    parser.add_argument("--target", type=int, default=800, help="目标样本数")
    parser.add_argument("--seed", type=int, default=20261211)
    parser.add_argument(
        "--embedding-mode", choices=["local", "api", "none"], default=None
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("elastic_transport").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    random.seed(args.seed)

    embedding_cfg = load_embedding_config()
    if args.embedding_mode:
        embedding_cfg = type(embedding_cfg)(
            mode=args.embedding_mode,
            model=embedding_cfg.model,
            base_url=embedding_cfg.base_url,
            api_key=embedding_cfg.api_key,
            dimension=embedding_cfg.dimension,
        )

    # 评测集问题必须排除，否则微调会直接背下答案
    eval_questions = {
        json.loads(line)["question"]
        for line in Path(args.eval_set).read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    logger.info("评测集 %d 题，已加入去重黑名单", len(eval_questions))

    catalog = load_catalog(load_meta_config())
    recall = RecallService(catalog, load_es_config(), embedding_cfg)
    executor = DorisExecutor(load_doris_config())
    logger.info("召回模式: %s", recall.recall_mode)

    candidates = enumerate_candidates()
    random.shuffle(candidates)
    logger.info("候选组合 %d 个，目标采样 %d 条", len(candidates), args.target)

    records: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    seen_sql: set[str] = set()
    recall_cache: dict[tuple[str, ...], dict[str, Any]] = {}

    for metric, period, dim_name in candidates:
        if len(records) >= args.target:
            break

        dim = DIMENSIONS[dim_name] if dim_name else None
        template = metric.dim_sql if dim_name else metric.plain_sql
        if template is None:
            continue
        sql = render_sql(template, period or PERIODS[-1], dim)
        question = build_question(metric, period, dim_name)

        if question in eval_questions or sql in seen_sql:
            rejected.append({"question": question, "reason": "与评测集或已有样本重复"})
            continue
        seen_sql.add(sql)

        result = executor.execute(sql)
        if not result.ok:
            rejected.append({"question": question, "reason": f"SQL 执行失败: {result.error}"})
            continue
        if result.row_count == 0:
            rejected.append({"question": question, "reason": "结果为空"})
            continue

        terms = list(metric.terms)
        if dim_name:
            terms.extend(DIMENSIONS[dim_name]["terms"])
        tkey = tuple(terms)
        if tkey not in recall_cache:
            recall_cache[tkey] = recall.recall(terms, ["column", "metric", "value"])
        contexts = [recall_cache[tkey]]

        messages = build_messages(question, contexts)
        records.append(
            {
                "conversations": [
                    {"from": "system", "value": messages[0]["content"]},
                    {"from": "human", "value": messages[1]["content"]},
                    {"from": "gpt", "value": sql},
                ],
                "meta": {
                    "metric": metric.name,
                    "focus": metric.focus,
                    "period": period.label if period else None,
                    "dimension": dim_name,
                    "row_count": result.row_count,
                },
            }
        )

        if len(records) % 100 == 0:
            logger.info("已生成 %d 条", len(records))

    out_path = Path(args.output)
    with out_path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    by_focus: dict[str, int] = {}
    by_dim: dict[str, int] = {}
    for record in records:
        meta = record["meta"]
        by_focus[meta["focus"]] = by_focus.get(meta["focus"], 0) + 1
        key = meta["dimension"] or "无维度"
        by_dim[key] = by_dim.get(key, 0) + 1

    chars = [len(r["conversations"][1]["value"]) for r in records]
    report = {
        "target": args.target,
        "accepted": len(records),
        "rejected": len(rejected),
        "recall_mode": recall.recall_mode,
        "by_focus": by_focus,
        "by_dimension": by_dim,
        "context_chars": {
            "min": min(chars) if chars else 0,
            "max": max(chars) if chars else 0,
            "mean": int(sum(chars) / len(chars)) if chars else 0,
        },
        "rejected_samples": rejected[:20],
    }
    report_path = Path(args.report) if args.report else out_path.with_suffix(".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info("完成: %d 条写入 %s，%d 条淘汰，报告 %s", len(records), out_path, len(rejected), report_path)
    return 0 if records else 1


if __name__ == "__main__":
    sys.exit(main())
