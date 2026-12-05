# 压测记录：告警接入层

- 日期：2026-11-27
- 机器：Windows 10 (build 26300) / RTX 4060 Laptop 8G / 服务端与压测客户端同机
- 被测服务：`uvicorn app.main:app --port 8090`（单进程、默认 worker 数）
- 脚本：`locustfile.py::AlertIngestUser`（每条请求 1–3 个告警，`POST /webhook/alertmanager`，Bearer 鉴权）
- 命令：

```powershell
$env:PYTHONUTF8='1'   # 否则 locust 用 GBK 读 pyproject.toml 会报 UnicodeDecodeError
.\.venv\Scripts\locust.exe -f locustfile.py AlertIngestUser --headless `
    -u 200 -r 40 -t 30s --host http://127.0.0.1:8090 `
    --csv report\locust-200 --html report\locust-200.html --only-summary
```

## 结果

| 并发 | 请求数 | 失败 | 吞吐(RPS) | P50(ms) | P95(ms) | P99(ms) | Max(ms) |
|---|---|---|---|---|---|---|---|
| 50 | 4581 | 0 | 152.4 | 3 | 7 | 16 | 485 |
| 100 | 9040 | 0 | 297.0 | 2 | 7 | 32 | 1038 |
| 200 | 17217 | 0 | 576.2 | 9 | 70 | 130 | 600 |

服务端资源（200 并发那轮，测试窗口 32.1s）：

- CPU 消耗 22.73s ≈ **单核 70.7%**
- RSS **100 MB**，线程 8
- 同窗口内 Postgres / Redis 容器 CPU 均为 0%（本轮不碰库）

## 怎么读这组数

1. **吞吐随并发线性增长**（152 → 297 → 576 RPS），P50 仍是 2–9ms，服务端 CPU 才 71% 单核 —— 瓶颈不在被测服务，而在**同机的 Locust 客户端**（单进程 generator，与 uvicorn 抢 CPU）。要压出真实上限得把 Locust 拆到另一台机器或用 `--processes` 分布式。
2. **P99 从 16ms 涨到 130ms**（200 并发），对应的是排队而不是单请求变慢：P50 只从 3ms 到 9ms，Max 里 485/1038ms 的离群值更像 Windows 调度与 GC 毛刺。
3. **0 失败**，`webhook_alerts_total{result="accepted"}` 与服务端 `http_requests_total` 计数与客户端发起数一致，说明服务端没有丢请求。

## 这轮压测**不能**证明什么（重要）

`/webhook/alertmanager` 目前仍是桩：校验鉴权、算指纹、返回 202，**没有落库、没有入队、没有模型调用**。所以：

- 这组数字只代表**接入层骨架**的吞吐与延迟，不代表产品容量。
- 设计文档 8/9 节要的「50 并发 + 队列积压 + 诊断 P99（单卡 7B-AWQ，模型侧并发 ≤ 8）」必须等 D3（落库入队）与 D4（模型接入）之后重测，届时 P99 会被模型推理主导，量级完全不同。
- 目前 `diagnose_queue_depth` 恒为 0，这个指标要等 arq worker 真正消费才有意义。

## 复跑与产物

- HTML 报告：`report\locust-50.html`、`report\locust-100.html`、`report\locust-200.html`
- CSV：`report\locust-<并发>_stats.csv`、`_stats_history.csv`、`_failures.csv`
- 汇总成表：`.\.venv\Scripts\python.exe scripts\locust_report.py report\locust-50_stats.csv report\locust-100_stats.csv report\locust-200_stats.csv`

## 踩到的两个坑

1. **locust 读 `pyproject.toml` 用系统 ANSI 编码（GBK）**，遇到中文字节直接 `unicode decode error`。解决：`PYTHONUTF8=1`（已写进上面的命令）。
2. **uvicorn 默认 access log 会把每条请求打一行**，200 并发 30s 就是 1.7 万行，塞爆终端与日志。压测时用 `--no-access-log`，吞吐指标看 `/metrics` 与 Locust CSV。

> CSV 里的请求数/RPS 比控制台略小（如 200 并发轮 17061/587 vs 17217/576.2），是 Locust 退出时最后一次落盘截断，以控制台终值与本表为准。
