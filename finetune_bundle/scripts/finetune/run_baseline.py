"""用 vLLM 跑评测集基线，并按执行准确率打分。

评分口径：把模型生成的 SQL 打到 Doris 执行，与标准 SQL 的结果集指纹比对。
不做 SQL 字符串比对，同一问题的多种等价写法都算对。

用法：
  python run_baseline.py --model <路径> --eval-set <jsonl> --output <jsonl>
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

from evalgen.config import load_doris_config
from evalgen.executor import DorisExecutor
from evalgen.prompt import build_messages

logger = logging.getLogger("run_baseline")

_SQL_BLOCK = re.compile(r"```(?:sql)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_BARE_SQL = re.compile(r"((?:WITH|SELECT)\b.*)", re.DOTALL | re.IGNORECASE)


def extract_sql(text: str) -> str:
    """从模型输出里提取 SQL。

    优先取代码块，没有代码块时取第一处 SELECT/WITH 起始的内容。
    """
    block = _SQL_BLOCK.search(text)
    if block:
        return block.group(1).strip().rstrip(";").strip()
    bare = _BARE_SQL.search(text)
    if bare:
        return bare.group(1).strip().rstrip(";").strip()
    return text.strip().rstrip(";").strip()


def score_record(
    record: dict[str, Any], generated_sql: str, executor: DorisExecutor
) -> dict[str, Any]:
    """执行生成 SQL 并与标准结果比对。"""
    result = executor.execute(generated_sql)
    gold = record["gold_result"]

    if not result.ok:
        return {
            "correct": False,
            "reason": "exec_error",
            "error": result.error,
            "gen_row_count": 0,
            "gen_columns": [],
        }

    matched = result.fingerprint == gold["fingerprint"]
    reason = "match" if matched else "result_mismatch"
    return {
        "correct": matched,
        "reason": reason,
        "error": None,
        "gen_row_count": result.row_count,
        "gen_columns": result.columns,
        "gen_fingerprint": result.fingerprint,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="跑评测集基线")
    parser.add_argument("--model", required=True, help="模型本地路径")
    parser.add_argument("--eval-set", required=True, help="评测集 jsonl")
    parser.add_argument("--output", required=True, help="逐题结果 jsonl")
    parser.add_argument("--summary", default="", help="汇总 json，默认与 output 同名 .summary.json")
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.90)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题，0 表示全部")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from vllm import LLM, SamplingParams

    records = [
        json.loads(line)
        for line in Path(args.eval_set).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.limit:
        records = records[: args.limit]
    logger.info("评测集 %d 题", len(records))

    llm = LLM(
        model=args.model,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
        trust_remote_code=True,
        enforce_eager=False,
    )
    sampling = SamplingParams(
        temperature=args.temperature, max_tokens=args.max_tokens
    )

    prompts = [
        llm.get_tokenizer().apply_chat_template(
            build_messages(r["question"], r["recall_contexts"]),
            tokenize=False,
            add_generation_prompt=True,
        )
        for r in records
    ]
    logger.info("生成中...")
    outputs = llm.generate(prompts, sampling)

    executor = DorisExecutor(load_doris_config())

    results: list[dict[str, Any]] = []
    for record, output in zip(records, outputs, strict=True):
        raw = output.outputs[0].text
        generated = extract_sql(raw)
        scored = score_record(record, generated, executor)
        results.append(
            {
                "id": record["id"],
                "capability": record["capability"],
                "difficulty": record["difficulty"],
                "question": record["question"],
                "gold_sql": record["gold_sql"],
                "generated_sql": generated,
                "raw_output": raw,
                **scored,
            }
        )
        logger.info(
            "[%s] %s %s/%s",
            record["id"],
            "OK " if scored["correct"] else "ERR",
            record["capability"],
            scored["reason"],
        )

    out_path = Path(args.output)
    with out_path.open("w", encoding="utf-8") as fh:
        for result in results:
            fh.write(json.dumps(result, ensure_ascii=False) + "\n")

    total = len(results)
    correct = sum(1 for r in results if r["correct"])

    def breakdown(key: str) -> dict[str, dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for result in results:
            groups.setdefault(result[key], []).append(result)
        return {
            name: {
                "total": len(items),
                "correct": sum(1 for i in items if i["correct"]),
                "accuracy": round(
                    sum(1 for i in items if i["correct"]) / len(items), 4
                ),
            }
            for name, items in sorted(groups.items())
        }

    failure_reasons: dict[str, int] = {}
    for result in results:
        if not result["correct"]:
            failure_reasons[result["reason"]] = failure_reasons.get(result["reason"], 0) + 1

    summary = {
        "model": args.model,
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "by_capability": breakdown("capability"),
        "by_difficulty": breakdown("difficulty"),
        "failure_reasons": failure_reasons,
    }

    summary_path = Path(args.summary) if args.summary else out_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info(
        "基线准确率 %d/%d = %.1f%%，汇总 %s",
        correct,
        total,
        100 * correct / total if total else 0,
        summary_path,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
