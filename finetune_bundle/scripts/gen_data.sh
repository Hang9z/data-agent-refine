#!/bin/bash
set -e
export EVAL_EMBEDDING_MODE=local
export EVAL_EMBEDDING_MODEL=/root/autodl-tmp/models/bge-m3
cd /root/autodl-tmp/work/finetune

echo "=== Step 1: build_eval_set.py ==="
/root/miniconda3/envs/lf311/bin/python build_eval_set.py \
  --embedding-mode local \
  --output /root/autodl-tmp/work/eval_set_v3.jsonl \
  --report /root/autodl-tmp/work/eval_report_v3.json

echo "=== Step 2: build_train_set.py ==="
/root/miniconda3/envs/lf311/bin/python build_train_set.py \
  --eval-set /root/autodl-tmp/work/eval_set_v3.jsonl \
  --output /root/autodl-tmp/work/train_set_v2.jsonl \
  --report /root/autodl-tmp/work/train_set_v2.report.json \
  --target 800 \
  --seed 20261211

echo "=== Step 3: curate_train.py ==="
/root/miniconda3/envs/lf311/bin/python /root/autodl-tmp/work/curate_train.py
echo "GEN_DATA_DONE"
