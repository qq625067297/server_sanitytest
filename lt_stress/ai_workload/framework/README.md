# C 层：真实框架验收（模板）

脚本不强制绑定模型路径。A/B 用 `ai_workload_runner` 通过后，按下面模板手工/半自动验收。

监控（另开窗口）：

```bash
cd /opt/stress/ai_workload
./monitor.sh ./logs/monitor_C
# 或
watch -n 1 'nvidia-smi --query-gpu=index,pcie.link.gen.current,pcie.link.width.current,utilization.gpu,power.draw,temperature.gpu --format=csv'
dmesg -wT | grep -iE 'NVRM|Xid|AER|pcie'
```

## C1 单机训练（TP 同 SW）

```bash
# TP=4 绑同 Switch（NUMA0 / same_sw_a）
export CUDA_VISIBLE_DEVICES=0,1,2,3
export NCCL_DEBUG=WARN
export NCCL_P2P_LEVEL=SYS

torchrun --nproc_per_node=4 train.py \
  --model <7B或13B路径> \
  --per_device_batch 1 --seq 2048 --max_steps 200 \
  2>&1 | tee /tmp/wl_C1_train.txt
```

通过：step time 稳定、无 NCCL timeout、无掉卡；PCIe 保持 Gen4。

## C2 推理（prefill + decode）

```bash
export CUDA_VISIBLE_DEVICES=0,1,2,3
python -m vllm.entrypoints.openai.api_server \
  --model <模型> \
  --tensor-parallel-size 4 \
  --max-model-len 8192 \
  2>&1 | tee /tmp/wl_C2_vllm_server.txt

# 另窗压测：大 prompt（prefill）+ 并发短生成（decode）10～30min
# vllm bench serve ... 或自写请求脚本
```

通过：tokens/s 抖动可接受、无 hang/OOM。

## C3 MoE / 重通信

```bash
# 按 Mixtral / DeepSeek-MoE 框架文档配置 TP+EP
export NCCL_DEBUG=WARN
export NCCL_DEBUG_SUBSYS=INIT,GRAPH,TUNING
# ... 启动训练/推理
```

通过：对比 A 层 8 卡 A2A 基线，业务侧无异常超时。

## C4 多机（有第二台再做）

```bash
# 先保证单机 suite_baseline + suite_mixed 过关
torchrun --nnodes=2 --nproc_per_node=8 --node_rank=$RANK \
  --master_addr=$MASTER --master_port=29500 train.py ...
```

## 记录模板

| 项 | 填写 |
|---|---|
| 配置 | TP/DP/PP/batch/seq |
| 吞吐 | tokens/s 或 samples/s |
| step time | avg / p99 |
| GPU util | % |
| 异常 | Xid / hang / OOM / NCCL timeout |
| 对比 A | busbw 是否异常偏离基线 |
