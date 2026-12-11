# Qwen2.5-Coder-7B Text-to-SQL 微调与评测归档

本目录记录了针对 `dataagent` 电商问数场景（Doris SQL 方言）的 `Qwen2.5-Coder-7B-Instruct` LoRA 微调实验、数据集、评测对比结果与可复现脚本。

## 目录结构

- `adapter_ckpt30/`：A800-SXM4-80GB 上训练至 1.0 Epoch（Step 30）的 LoRA 权重（`r=16, alpha=32, lora_target=all`，仅含推理/部署必需文件）。
- `datasets/`：
  - `eval_set_v3.jsonl`：29 题线上同构召回评测集（0 淘汰）。
  - `train_set_v2.jsonl`：800 条 ShareGPT 格式原始训练集。
  - `train_set_v3_curated.jsonl`：按 `(metric, dimension)` 去重配平后的 263 条精选训练集（100% 保留全部 43 个指标与 81 种 SQL 结构）。
- `eval_results/`：同机、同 `eval_set_v3.jsonl`、同推理引擎（`transformers` + `sdpa` + 贪心解码）的微调前后逐题评测结果与汇总。
- `configs_and_logs/`：A800 训练配置、`trainer_log.jsonl`、完整训练日志及 `LLaMA-Factory` 长序列 `logits_to_keep` 省显存补丁。
- `scripts/`：评测集/训练集生成脚本（含 ES `_source=["payload"]` 加速与词表缓存补丁）、精选脚本与对比评测脚本。

## 评测效果对比（29 题 Doris 执行准确率）

| 维度 | 微调前（Base） | 微调后（`checkpoint-30`） | 变化 |
| :--- | :--- | :--- | :--- |
| 总准确率 | `12 / 29` (`41.4%`) | **`19 / 29` (`65.5%`)** | **+7 题 (+24.1 pt)** |
| `metric_calc` | `2 / 12` (`16.7%`) | **`9 / 12` (`75.0%`)** | **+58.3 pt** |
| `multi_join` | `0 / 4` (`0.0%`) | **`1 / 4` (`25.0%`)** | **+25.0 pt** |
| `field_mapping` | `5 / 7` (`71.4%`) | `5 / 7` (`71.4%`) | 持平 |
| `value_norm` | `5 / 6` (`83.3%`) | `4 / 6` (`66.7%`) | -1 题 |
| `hard` 难题 | `1 / 10` (`10.0%`) | **`6 / 10` (`60.0%`)** | **+50.0 pt** |
