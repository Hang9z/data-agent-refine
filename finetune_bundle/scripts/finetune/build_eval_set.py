"""评测集生成入口。

流程：
  1. 加载元数据目录
  2. 逐个种子在 Doris 上执行标准 SQL，验证可执行并生成结果集指纹
  3. 按种子的检索轮次调用真实召回链路，生成多轮 recall 响应
  4. 校验标准 SQL 用到的表和字段是否都在召回上下文里，不在则判不合格
  5. 输出 jsonl 数据集与校验报告

不合格的种子不会进入数据集，而是写进报告的 rejected 列表，
避免评测集自带错误答案或「上下文里根本没有答案」的题。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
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
from evalgen.recall import RecallService
from evalgen.seeds import SEEDS, Seed

logger = logging.getLogger("build_eval_set")

_ALIAS_STOPWORDS = frozenset(
    {
        "on", "where", "group", "order", "having", "limit", "join",
        "inner", "left", "right", "full", "cross", "select", "union",
    }
)

# 拉链表的技术字段：表描述里写明「拉链」「版本」时，模型可以从上下文推断出来，
# 这类缺失不算题目不合格，但会记进 context_gaps 供分析。
_SCD_TECHNICAL_COLUMNS = frozenset(
    {"is_current", "effective_start_time", "effective_end_time"}
)
_SCD_TABLE_HINTS = ("拉链", "版本")


def resolve_sql_references(sql: str) -> tuple[set[str], set[tuple[str, str]]]:
    """解析 SQL 中的真实表名与「表.字段」引用，忽略表别名。

    返回 (涉及的表名集合, 显式带表前缀的字段引用集合)。
    裸字段（没有表前缀）无法可靠归属，不纳入校验。
    """
    alias: dict[str, str] = {}
    for match in re.finditer(
        r"\b(?:from|join)\s+([a-z_][a-z0-9_]*)(?:\s+(?:as\s+)?([a-z_][a-z0-9_]*))?",
        sql,
        re.IGNORECASE,
    ):
        table, alias_name = match.group(1).lower(), match.group(2)
        if alias_name and alias_name.lower() not in _ALIAS_STOPWORDS:
            alias[alias_name.lower()] = table
        alias.setdefault(table, table)

    references: set[tuple[str, str]] = set()
    for match in re.finditer(
        r"\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\b", sql, re.IGNORECASE
    ):
        prefix, column = match.group(1).lower(), match.group(2).lower()
        table = alias.get(prefix)
        if table:
            references.add((table, column))

    return set(alias.values()), references


def check_coverage(
    sql: str, contexts: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """校验召回上下文对标准 SQL 的覆盖情况。

    返回 (硬性缺失, 软性缺失)。
    硬性缺失：缺表，或缺业务字段，题目无法回答，应淘汰。
    软性缺失：缺拉链表技术字段，但表描述已提示这是拉链表，模型可推断，保留题目。
    """
    tables, references = resolve_sql_references(sql)
    have_tables: dict[str, dict[str, Any]] = {}
    have_columns: set[tuple[str, str]] = set()
    for context in contexts:
        for table in context["tables"]:
            have_tables[table["name"]] = table
        have_columns |= {(c["t_name"], c["name"]) for c in context["columns"]}

    hard = [f"{t}(表)" for t in sorted(tables - set(have_tables))]
    soft: list[str] = []
    for t, c in sorted(references):
        if t not in have_tables or (t, c) in have_columns:
            continue
        description = have_tables[t].get("description", "")
        inferable = c in _SCD_TECHNICAL_COLUMNS and any(
            hint in description for hint in _SCD_TABLE_HINTS
        )
        (soft if inferable else hard).append(f"{t}.{c}")
    return hard, soft


def build_record(
    seed: Seed, recall: RecallService, executor: DorisExecutor
) -> tuple[dict[str, Any] | None, str | None]:
    """构建单条评测记录。返回 (记录, 淘汰原因)。"""
    result = executor.execute(seed.gold_sql)
    if not result.ok:
        return None, f"标准 SQL 执行失败: {result.error}"

    contexts = [
        recall.recall(terms, seed.resource_types) for terms in seed.term_rounds
    ]

    hard_missing, soft_missing = check_coverage(seed.gold_sql, contexts)
    if hard_missing:
        return None, f"召回上下文缺少标准 SQL 依赖: {', '.join(hard_missing)}"

    record = {
        "id": seed.id,
        "capability": seed.capability,
        "difficulty": seed.difficulty,
        "question": seed.question,
        "recall_term_rounds": seed.term_rounds,
        "recall_resource_types": seed.resource_types,
        "recall_mode": recall.recall_mode,
        "recall_contexts": contexts,
        "context_gaps": soft_missing,
        "gold_sql": " ".join(seed.gold_sql.split()),
        "gold_result": {
            "columns": result.columns,
            "row_count": result.row_count,
            "ordered": result.ordered,
            "fingerprint": result.fingerprint,
            "preview": result.preview,
        },
        "gold_elapsed_ms": result.elapsed_ms,
        "notes": seed.notes,
    }
    return record, None


def main() -> int:
    parser = argparse.ArgumentParser(description="生成问数模型评测集")
    parser.add_argument("--output", default="eval_set.jsonl", help="输出 jsonl 路径")
    parser.add_argument("--report", default="eval_set_report.json", help="校验报告路径")
    parser.add_argument(
        "--embedding-mode",
        choices=["local", "api", "none"],
        default=None,
        help="覆盖向量召回模式，默认读环境变量 EVAL_EMBEDDING_MODE",
    )
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个种子，0 表示全部")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("elastic_transport").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    embedding_cfg = load_embedding_config()
    if args.embedding_mode:
        embedding_cfg = type(embedding_cfg)(
            mode=args.embedding_mode,
            model=embedding_cfg.model,
            base_url=embedding_cfg.base_url,
            api_key=embedding_cfg.api_key,
            dimension=embedding_cfg.dimension,
        )

    logger.info("加载元数据目录...")
    catalog = load_catalog(load_meta_config())
    logger.info(
        "目录: %d 表 / %d 字段 / %d 指标",
        len(catalog.tables),
        len(catalog.columns),
        len(catalog.metrics),
    )

    recall = RecallService(catalog, load_es_config(), embedding_cfg)
    logger.info("召回模式: %s", recall.recall_mode)

    executor = DorisExecutor(load_doris_config())

    seeds = SEEDS[: args.limit] if args.limit else SEEDS
    records: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []

    for seed in seeds:
        record, reason = build_record(seed, recall, executor)
        if record is None:
            logger.warning("[%s] 淘汰: %s", seed.id, reason)
            rejected.append({"id": seed.id, "question": seed.question, "reason": reason or ""})
            continue
        records.append(record)
        logger.info(
            "[%s] %s/%s 轮次 %d 字段 %d 结果 %d 行 %dms",
            seed.id,
            seed.capability,
            seed.difficulty,
            len(record["recall_contexts"]),
            sum(len(c["columns"]) for c in record["recall_contexts"]),
            record["gold_result"]["row_count"],
            record["gold_elapsed_ms"],
        )

    out_path = Path(args.output)
    with out_path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    by_capability: dict[str, int] = {}
    by_difficulty: dict[str, int] = {}
    for record in records:
        by_capability[record["capability"]] = by_capability.get(record["capability"], 0) + 1
        by_difficulty[record["difficulty"]] = by_difficulty.get(record["difficulty"], 0) + 1

    context_sizes = [
        len(json.dumps(r["recall_contexts"], ensure_ascii=False)) for r in records
    ]
    with_gaps = [
        {"id": r["id"], "gaps": r["context_gaps"]} for r in records if r["context_gaps"]
    ]

    report = {
        "total_seeds": len(seeds),
        "accepted": len(records),
        "rejected": len(rejected),
        "recall_mode": recall.recall_mode,
        "by_capability": by_capability,
        "by_difficulty": by_difficulty,
        "context_chars": {
            "min": min(context_sizes) if context_sizes else 0,
            "max": max(context_sizes) if context_sizes else 0,
            "mean": int(sum(context_sizes) / len(context_sizes)) if context_sizes else 0,
        },
        "records_with_soft_gaps": with_gaps,
        "rejected_details": rejected,
    }
    Path(args.report).write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    logger.info("完成: %d 条写入 %s，%d 条淘汰，报告 %s", len(records), out_path, len(rejected), args.report)
    return 0 if records else 1


if __name__ == "__main__":
    sys.exit(main())
