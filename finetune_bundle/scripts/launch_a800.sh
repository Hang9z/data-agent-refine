#!/bin/bash
cd /root/LLaMA-Factory
export HF_ENDPOINT=https://hf-mirror.com
export HF_HOME=/root/autodl-tmp/cache/hf
export TOKENIZERS_PARALLELISM=false
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
nohup /root/miniconda3/envs/lf311/bin/llamafactory-cli train /root/autodl-tmp/sql-sft/qwen25_coder_sql_sft_a800.yaml \
  > /root/autodl-tmp/work/train_a800.log 2>&1 &
echo "PID=$!" > /root/autodl-tmp/work/train_a800.pid
cat /root/autodl-tmp/work/train_a800.pid
