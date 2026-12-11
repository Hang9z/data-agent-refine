"""从 800 条 train_set_v2.jsonl 中去重与配平，构建高信息密度的精选训练集。"""
import json
from collections import defaultdict
from pathlib import Path

src = Path("/root/autodl-tmp/work/train_set_v2.jsonl")
dst = Path("/root/autodl-tmp/work/train_set_v3_curated.jsonl")
report_path = Path("/root/autodl-tmp/work/train_set_v3_curated.report.json")

rows = [json.loads(l) for l in src.read_text(encoding="utf-8").splitlines() if l.strip()]

# 对薄弱/高难模式保留全部；对高频模式按 (metric, dimension) 限制重复周期数
caps = {
    "scd_current": 99,
    "dual_subject": 99,
    "final_status": 3,
    "basic": 2,
}

grouped: dict[tuple[str, str | None], list[dict]] = defaultdict(list)
for r in rows:
    key = (r["meta"]["metric"], r["meta"]["dimension"])
    grouped[key].append(r)

selected = []
for key, items in grouped.items():
    focus = items[0]["meta"]["focus"]
    cap = caps.get(focus, 2)
    if len(items) <= cap:
        selected.extend(items)
    else:
        # 均匀抽取不同时间周期（月度/季度/上半年/全年）
        step = len(items) / cap
        picked = [items[int(i * step)] for i in range(cap)]
        selected.extend(picked)

import random
random.Random(20261211).shuffle(selected)

with dst.open("w", encoding="utf-8") as fh:
    for r in selected:
        fh.write(json.dumps(r, ensure_ascii=False) + "\n")

by_focus: dict[str, int] = defaultdict(int)
by_dim: dict[str, int] = defaultdict(int)
metrics = set()
combos = set()
for r in selected:
    m = r["meta"]
    by_focus[m["focus"]] += 1
    by_dim[m["dimension"] or "无维度"] += 1
    metrics.add(m["metric"])
    combos.add((m["metric"], m["dimension"]))

report = {
    "source_count": len(rows),
    "curated_count": len(selected),
    "unique_metrics": len(metrics),
    "unique_metric_dim_pairs": len(combos),
    "by_focus": dict(by_focus),
    "by_dimension": dict(by_dim),
}
report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
