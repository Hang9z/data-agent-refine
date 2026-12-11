"""用 transformers + peft 在同一进程内对 checkpoint 与基模做 29 题同口径对比评测。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

sys.path.insert(0, "/root/autodl-tmp/work/finetune")
from evalgen.config import load_doris_config
from evalgen.executor import DorisExecutor
from evalgen.prompt import build_messages
from run_baseline import extract_sql, score_record


def summarize(results: list[dict[str, Any]], label: str) -> dict[str, Any]:
    total = len(results)
    correct = sum(1 for r in results if r["correct"])

    def breakdown(key: str) -> dict[str, dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in results:
            groups.setdefault(r[key], []).append(r)
        return {
            name: {
                "total": len(items),
                "correct": sum(1 for i in items if i["correct"]),
                "accuracy": round(sum(1 for i in items if i["correct"]) / len(items), 4),
            }
            for name, items in sorted(groups.items())
        }

    failure_reasons: dict[str, int] = {}
    for r in results:
        if not r["correct"]:
            failure_reasons[r["reason"]] = failure_reasons.get(r["reason"], 0) + 1

    return {
        "model": label,
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "by_capability": breakdown("capability"),
        "by_difficulty": breakdown("difficulty"),
        "failure_reasons": failure_reasons,
    }


def eval_pass(
    model: Any,
    tokenizer: Any,
    records: list[dict[str, Any]],
    executor: DorisExecutor,
    label: str,
    out_path: Path,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    t_start = time.time()
    for idx, record in enumerate(records, start=1):
        prompt = tokenizer.apply_chat_template(
            build_messages(record["question"], record["recall_contexts"]),
            tokenize=False,
            add_generation_prompt=True,
        )
        inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
        prompt_len = inputs["input_ids"].shape[1]
        with torch.inference_mode():
            out_ids = model.generate(
                **inputs,
                max_new_tokens=1024,
                do_sample=False,
                pad_token_id=tokenizer.eos_token_id,
            )
        raw = tokenizer.decode(out_ids[0][prompt_len:], skip_special_tokens=True)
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
        status = "OK " if scored["correct"] else "ERR"
        print(
            f"[{label}] {idx:02d}/{len(records)} [{record['id']}] {status} "
            f"{record['capability']}/{scored['reason']}",
            flush=True,
        )

    with out_path.open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    summary = summarize(results, label)
    summary["elapsed_sec"] = round(time.time() - t_start, 1)
    summary_path = out_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"=== [{label}] {summary['correct']}/{summary['total']} = "
        f"{summary['accuracy']*100:.1f}% ({summary['elapsed_sec']}s) ===",
        flush=True,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-model", default="/root/autodl-tmp/models/Qwen2.5-Coder-7B-Instruct")
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--eval-set", default="/root/autodl-tmp/work/eval_set_v3.jsonl")
    parser.add_argument("--out-lora", required=True)
    parser.add_argument("--out-base", default="")
    args = parser.parse_args()

    records = [
        json.loads(l)
        for l in Path(args.eval_set).read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    executor = DorisExecutor(load_doris_config())

    print("Loading tokenizer & base model...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.base_model)
    base_model = AutoModelForCausalLM.from_pretrained(
        args.base_model,
        dtype=torch.bfloat16,
        attn_implementation="sdpa",
        device_map="cuda:0",
    )
    print("Loading LoRA adapter:", args.adapter, flush=True)
    model = PeftModel.from_pretrained(base_model, args.adapter)
    model.eval()

    eval_pass(model, tokenizer, records, executor, "finetuned_ckpt30", Path(args.out_lora))

    if args.out_base:
        with model.disable_adapter():
            eval_pass(model, tokenizer, records, executor, "base_qwen25coder7b", Path(args.out_base))


if __name__ == "__main__":
    main()
