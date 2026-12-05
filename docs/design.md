# AIOps 告警处置 Agent 项目设计文档

- **版本**：v1.0
- **日期**：2026-11-26
- **适用场景**：生产级告警处置系统的设计参考
- **项目周期**：4 周（28 天）
- **硬件条件**：单卡 NVIDIA GPU，显存 ≥ 8GB
- **文档定位**：项目设计文档（实现进度与缺口见 [roadmap.md](roadmap.md)）

---

## 目录

1. [项目概述](#1-项目概述)
2. [出发点](#2-出发点)
3. [目标与非目标](#3-目标与非目标)
4. [功能范围与交付物](#4-功能范围与交付物)
5. [总体架构](#5-总体架构)
6. [核心设计](#6-核心设计)
7. [数据模型](#7-数据模型)
8. [指标定义](#8-指标定义)
9. [评测方案](#9-评测方案)
10. [30 个评测场景清单](#10-30-个评测场景清单)
11. [四周实施计划](#11-四周实施计划)
12. [代码仓库结构](#12-代码仓库结构)
13. [工程复盘与设计追问](#13-工程复盘与设计追问)
14. [风险与应对](#14-风险与应对)
15. [附录](#15-附录)

---

## 1. 项目概述

### 1.1 一句话定义

> **AIOps 告警处置 Agent**：监控告警进入系统后，先做去重聚类，再检索处置手册与历史工单、调用指标/日志/变更接口收集证据，由大模型给出**带证据的根因假设和处置方案**；中高风险动作转人工审批，执行后自动验证，失败自动回滚，全过程可审计、可复盘。

### 1.2 项目定位

它**不是**“自动修 bug”的系统，也**不是**“全自主 Agent”。它的定位是：

- **一个任务编排系统**：用显式状态机把“接入 → 诊断 → 方案 → 审批 → 执行 → 验证 → 复盘”串起来；
- **一个受控的 AI 能力层**：模型只在“诊断”和“方案生成”两个节点介入，其余全部由确定性代码控制；
- **一个可评测的工程作品**：30 个故障场景、可自动跑批、指标有明确口径。

一句话概括：**“AI 负责取证和分析，代码负责流程和安全，人负责高风险决策。”**

### 1.3 技术栈（Python 主方案）

| 层 | 选型 | 说明 |
|---|---|---|
| 服务框架 | Python 3.11 + FastAPI | 异步、轻量、接口文档自动生成 |
| 任务队列 | Redis + RQ（或 Celery） | 告警异步处理，支持重试与死信 |
| 数据库 | PostgreSQL 16 + pgvector | 业务数据 + 向量检索一体，减少组件 |
| 模型服务 | vLLM + Qwen2.5-7B-Instruct-AWQ（4bit） | 权重约 4.5–5GB，加 KV cache 后 8G 卡很紧（限 max_model_len）；vLLM 无 Windows 原生包，见 1.4 |
| Embedding | bge-m3（CPU） | 中英混合，无需占显存 |
| Rerank | bge-reranker-base（CPU） | Top-8 精排到 Top-3 |
| 可观测 | Prometheus client + structlog + trace_id | 指标、结构化日志、全链路追踪 |
| 测试 | pytest + pytest-asyncio + pytest-html | 单测 + 场景跑批（html/junit 落盘） |
| 压测 | Locust | 50 并发验证队列与 P99 |
| 部署 | docker-compose | Postgres、Redis、vLLM、应用一键起 |

> 若服务层用 Java，见 [附录 B](#附录-b-java-技术栈替代方案)。

### 1.4 本机部署形态（Windows）

开发机是 Windows + RTX 4060 Laptop 8G，三件事必须提前定：

| 组件 | Windows 原生 | 采用方案 |
|---|---|---|
| Postgres + pgvector / Redis | Docker Desktop 可跑 | `docker compose up -d`，走镜像 |
| vLLM 模型服务 | **不支持**（vLLM 只发布 Linux wheel） | Docker Desktop 的 WSL2 后端跑 vllm 镜像；WSL2 不可用时改用 OpenAI 兼容 API（云或本地 Ollama/LM Studio），代码里只依赖 base_url |
| RQ 队列 | **不支持**（依赖 `os.fork`） | 换 arq（asyncio 原生，Windows 可跑）；或 Celery 的 `solo` / `threads` 池 |

> 好处：模型服务本来就是 HTTP 边界，换掉不碰业务代码；这正是"跨进程/跨语言解耦"的工程理由。

---

## 2. 出发点

### 2.1 真实痛点

1. **告警风暴**：一个根因（如磁盘满）会触发几十条告警——上游超时、下游 5xx、队列堆积。值班人员要先花十分钟判断“这些其实是同一件事”。
2. **处置依赖个人经验**：runbook 散落在 wiki、聊天记录、老员工脑子里；新人夜间遇到故障，第一反应是找人，不是查文档。
3. **人工操作易错**：重启、扩容、回滚做对了是常规操作，做错了就是二次故障；且没有统一审计，复盘靠回忆。
4. **知识不沉淀**：每次故障从头查，同样的坑反复踩。

### 2.2 现有方案为什么不够

| 方案 | 能力 | 缺口 |
|---|---|---|
| 阈值规则 | 匹配已知模式，触发告警 | 误报高；只能告警，不能处置 |
| 传统 AIOps | 异常检测、告警分类、关联分析 | 止步于“可能是什么”，不碰执行 |
| 纯大模型 Agent | 语义理解、工具调用、多步执行 | 不确定、不可控、成本高，不敢用于生产 |

### 2.3 为什么现在做

三个条件同时成熟：

- **function calling 稳定**：模型能可靠地按 schema 调工具；
- **运维 API 化**：重启、扩容、回滚、限流基本都有接口；
- **告警数据标准化**：Prometheus/Alertmanager 生态让输入格式统一。

> 要点：说清“为什么现在做”，证明你不是为了做 AI 而做 AI，而是看到了工程条件的变化。

---

## 3. 目标与非目标

### 3.1 目标

| 编号 | 目标 | 对应指标 |
|---|---|---|
| G1 | 缩短平均处置时长 | MTTR P50/P95 |
| G2 | 减少重复人工处置 | 人工介入率 |
| G3 | 沉淀处置经验 | 检索引用准确率 |
| G4 | 保证执行安全 | 误执行率 = 0，回滚成功率 |
| G5 | 形成可复用编排骨架 | 新增故障类型只加配置 |

### 3.2 非目标（明确不做）

- 不做**全自主** Agent：不让模型直接执行高风险操作；
- 不做监控采集系统本身：指标、日志、变更、执行接口全部 **mock**；
- 不训练、不微调模型：只做推理、编排与校验；
- 不追求覆盖所有故障：先做 **5 类 30 个场景**，做透；
- 不做代码级修复（定位到代码行、自动改代码）：那是另一个问题域。

> “非目标”同样重要：它说明边界被认真考虑过，而不是什么都想做什么都做不深。

---

## 4. 功能范围与交付物

### 4.1 功能清单（验收清单）

| 编号 | 功能 | 关键点 | 验收标准 |
|---|---|---|---|
| F1 | 告警接入 | 接入鉴权（Bearer/mTLS；Alertmanager 无原生 HMAC 验签）、schema 校验、幂等写入 | 重复投递只产生一条工单 |
| F2 | 去重与聚类 | 指纹去重、时间窗合并、拓扑聚合、抑制 | 30 条同源告警合并为 1 个事件 |
| F3 | 诊断 | RAG 检索 + 工具取证 + 根因假设（带证据） | 假设至少 2 条可追溯证据 |
| F4 | 方案生成 | 动作、参数、风险等级、预期效果、回滚方案 | 输出通过四道校验 |
| F5 | 审批 | 低风险自动、中高风险人工、超时升级 | 高危动作 100% 经审批 |
| F6 | 执行 | mock 执行、幂等键、超时、失败回滚 | 重复执行只生效一次 |
| F7 | 验证 | 执行后查健康指标，未恢复升级 | 不自动重试执行类动作 |
| F8 | 审计与复盘 | 全链路 trace、状态转移、故障报告 | 任一动作可追溯到人/模型/时间 |
| F9 | 评测 | 30 场景自动跑批、消融、边界用例 | 一键生成指标报告 |

### 4.2 交付物

- 代码仓库（含 README、架构图、状态机图、时序图）
- 评测报告（指标表 + 消融表 + 失败案例分析）
- 3 分钟 demo 录屏（从告警到 RESOLVED 的完整链路）
- 一页纸项目摘要
- 设计追问 Q&A（本文件第 13 节）

---

## 5. 总体架构

### 5.1 分层架构

```
┌─────────────────────────────────────────────────────────────┐
│ 接入层   FastAPI：webhook 验签 → schema 校验 → 落库 → 投队列  │
├─────────────────────────────────────────────────────────────┤
│ 编排层   状态机（DB 持久化 + 事件驱动 + 乐观锁）              │
│          决定下一步调谁：去重 / 诊断 / 审批 / 执行 / 验证      │
├─────────────────────────────────────────────────────────────┤
│ 能力层                                                        │
│  ├─ 知识层  RAG：runbook + 历史工单 → 混合检索 → rerank       │
│  ├─ 工具层  网关：统一 schema、鉴权、超时、重试、限流、审计    │
│  └─ 模型层  vLLM + Qwen2.5-7B：诊断假设 / 处置方案            │
├─────────────────────────────────────────────────────────────┤
│ 执行层   执行器：幂等键、审批令牌、执行前快照、失败回滚        │
├─────────────────────────────────────────────────────────────┤
│ 支撑层   Postgres（业务+向量） / Redis（队列+缓存）            │
│          Prometheus + structlog + trace_id（可观测）          │
└─────────────────────────────────────────────────────────────┘
```

### 5.2 组件职责

| 组件 | 职责 | 不做什么 |
|---|---|---|
| 接入层 | 验签、校验、幂等落库、入队 | 不做业务判断 |
| 去重器 | 指纹计算、时间窗合并、拓扑聚合、抑制 | 不调模型 |
| 状态机 | 状态流转、持久化、恢复、超时推进 | 不直接调模型 |
| 诊断器 | 组装证据、调模型、解析与校验输出 | 不执行动作 |
| 审批服务 | 风险分级、审批单、超时升级 | 不信任模型的风险标注 |
| 执行器 | 幂等执行、快照、回滚 | 不自动重试执行类动作 |
| 验证器 | 查健康指标、判定恢复 | 不重试执行 |
| 审计 | 记录 who/when/what/before/after | 不可篡改（追加写） |

### 5.3 技术选型理由

- **Postgres + pgvector 而不是独立向量库**：数据量小（万级 chunk），少一个组件就少一类故障；若被问“为什么不用 Milvus”：规模不需要，运维成本优先。
- **自研状态机而不是 LangGraph**：状态要持久化、可恢复、可单测、可审计；黑盒编排出问题难定位。可先用框架做原型，核心状态自己实现。
- **vLLM 而不是 Ollama**：需要并发和吞吐，vLLM 的 PagedAttention 更稳；8G 显存用 AWQ 4bit 刚好。
- **Redis 队列而不是 Kafka**：单机场景，Kafka 过重；但要讲清“如果规模上来会换成 Kafka”。

---

## 6. 核心设计

### 6.1 告警模型与去重聚类

**输入**：Prometheus Alertmanager Webhook（JSON）。

**指纹与时间窗**：

```
key = sha256(json.dumps([service, alertname, sorted(labels)], ensure_ascii=False, separators=(",", ":")))
```

- 指纹计算**不含时间**：先按 key 找最近 300s 内的主告警，命中则合并为“关联告警”，否则新建主告警——这是**滑动窗口**，避免 `floor(ts/300)` 固定桶在窗口边界漏合并；
- `labels` 只取稳定维度（service、cluster、instance），不要放会变化的 `pod` 哈希、`job` 等，否则指纹去重失效。

**三层去重**：

1. **指纹级**：完全相同的告警直接合并；
2. **时间窗级**：同一服务、同一指标族，在 5 分钟内合并；
3. **拓扑级**：按服务依赖图聚合——上游服务的根因告警作为父事件，下游的超时/5xx 作为症状挂到父事件下（配置 `symptom_of` 规则）。

**抑制规则**：若 A 是 B 的已知症状（配置表），B 触发时抑制 A 的独立工单。

**告警恢复**：Alertmanager 的 `resolved` 通知按 key 匹配，更新 `alerts.status = resolved` 与 `ends_at`；工单下关联告警全部恢复且无执行中动作时，工单置 `RESOLVED`（有过执行动作的仍需验证通过）。

**输出**：一个 `incident`，包含主告警 + 关联告警列表 + 服务拓扑上下文。

### 6.2 状态机

#### 状态定义

| 状态 | 含义 | 是否终态 |
|---|---|---|
| RECEIVED | 已接收，待去重 | 否 |
| DEDUPED | 去重完成，已建工单 | 否 |
| DIAGNOSING | 诊断中（检索+取证+模型） | 否 |
| PROPOSED | 已生成方案，待分级 | 否 |
| AWAITING_APPROVAL | 等待人工审批 | 否 |
| EXECUTING | 执行中 | 否 |
| VERIFYING | 执行后验证中 | 否 |
| ROLLING_BACK | 回滚中 | 否 |
| RESOLVED | 已恢复 | 是 |
| ESCALATED | 升级人工 | 是 |
| DEGRADED | 降级（模型不可用，仅规则建议） | 否 |
| ROLLED_BACK | 已回滚 | 是 |

#### 转移表

| 当前状态 | 事件 | 处理 | 下一状态 |
|---|---|---|---|
| RECEIVED | alert_received | 算指纹、查重 | DEDUPED |
| DEDUPED | dedup_done | 建工单、入诊断队列 | DIAGNOSING |
| DIAGNOSING | diagnosis_ok | 存诊断、生成方案、分级 | PROPOSED |
| DIAGNOSING | model_timeout / invalid_output（重试后） | 生成规则建议 | DEGRADED |
| DEGRADED | - | 转人工 | ESCALATED |
| PROPOSED | risk = low | 自动放行 | EXECUTING |
| PROPOSED | risk = medium/high | 创建审批单 | AWAITING_APPROVAL |
| AWAITING_APPROVAL | approved | 校验审批令牌 | EXECUTING |
| AWAITING_APPROVAL | rejected / timeout | 记录理由、通知 | ESCALATED |
| EXECUTING | exec_ok | 存结果与快照 | VERIFYING |
| EXECUTING | exec_fail | 触发回滚 | ROLLING_BACK |
| VERIFYING | healthy | 关闭工单、生成复盘 | RESOLVED |
| VERIFYING | not_healthy | 升级（不自动重试） | ESCALATED |
| ROLLING_BACK | rollback_ok | 记录回滚结果 | ROLLED_BACK |
| ROLLING_BACK | rollback_fail | 页面告警 + 通知 | ESCALATED |
| 任意非终态 | manual_takeover | 记录操作人与原因 | ESCALATED |
| 任意非终态 | alerts_resolved | 关联告警全部恢复（有执行动作时需 verify 通过） | RESOLVED |

#### 持久化与恢复

- 每次状态转移写 `incident_events`（事件表）+ 更新 `incidents.state`，同一事务；
- `incidents.version` 做乐观锁，防止并发推进；
- 进程重启后扫描非终态工单，按“最后事件 + 超时策略”继续推进；
- 所有转移必须幂等：重复消费同一事件不产生二次效果（事件表唯一索引 `(incident_id, seq)`）。

### 6.3 RAG 设计

**知识源**：

| 类型 | 格式 | 元数据 |
|---|---|---|
| 处置手册 runbook | Markdown | service、symptom、version、updated_at |
| 历史工单 | JSON | incident_id、root_cause、actions、resolved_at |
| 变更记录 | JSON | service、change_type、operator、时间 |

**切分**：按标题层级切（H2/H3），单块 ≤ 512 tokens，重叠 64；表格单独成块并保留表头。

**索引**：pgvector（bge-m3，1024 维）+ Postgres 词法检索（`tsvector` + GIN）。

- 中文分词：装 `pg_jieba` 扩展（官方 `pgvector/pgvector:pg16` 镜像不带，需自建）；不装扩展则在应用层用 jieba 切词后写入 `tsvector`；
- **Postgres 原生没有 BM25**，`ts_rank` 只是 TF-IDF 近似；确需真正的 BM25 词法检索，需另装 ParadeDB `pg_bm25` / VectorChord-BM25，或把词法检索放到应用层（本方案优先应用层，少一个组件）。

**检索**：

1. 查询改写：把告警名 + 服务名 + 关键症状拼成检索 query；
2. 混合召回：向量 Top-20 + 词法检索 Top-20（jieba 切词 + tsvector 排序，必要时换 BM25 扩展）；
3. RRF 融合 → Top-8；
4. rerank（bge-reranker-base）→ Top-3；
5. 带来源编号注入 prompt（`[R1]`、`[R2]`）。

**拒答**：**rerank 后 Top-1 分数**（或向量相似度）低于阈值 → 明确告诉模型“无匹配手册”，走规则兜底或直接转人工，**不许自由发挥**。注意：RRF 融合分只表示排位、跨 query 不可比，不能拿来做阈值判断。

> 要点：RAG 的上限由检索决定；需要讲清“为什么混合检索”“为什么 rerank”“召回不到怎么办”。

### 6.4 工具网关

#### 工具清单（全部 mock）

| 工具 | 入参 | 返回 | 超时 |
|---|---|---|---|
| `query_metrics` | service, metric, window, step | 时序点列表 + 统计值 | 3s |
| `query_logs` | service, keyword, window, limit | 日志片段列表 | 3s |
| `query_changes` | service, window | 变更记录列表 | 3s |
| `search_runbook` | symptom, service | RAG 片段 + 来源 | 2s |
| `search_incidents` | symptom, service | 相似历史工单 | 2s |
| `execute_action` | action, target, params, approval_token | 执行结果 + 快照 | 30s |
| `verify_health` | service, checks | 健康检查结果 | 5s |

#### 统一契约

```json
{
  "ok": true,
  "data": {},
  "error": {"code": "", "message": ""},
  "trace_id": "",
  "latency_ms": 0
}
```

#### 网关策略（每个都要能讲）

- **鉴权**：服务间用短期 token；执行类工具额外校验审批令牌；
- **超时**：读类 3s、执行类 30s，超时即失败，不无限等；
- **重试**：只对读类做 1 次重试（指数退避）；**执行类不重试**；
- **限流**：按服务维度令牌桶，防止模型疯狂调工具；
- **审计**：每次调用记录入参、出参摘要、耗时、调用方；
- **降级**：工具连续失败 → 返回“数据不可用”，诊断降级为规则建议。

### 6.5 模型层

#### 调用策略

- 模型只做两件事：**DIAGNOSING 生成根因假设**、**PROPOSED 生成处置方案**；
- 两次调用分离（先诊断、后方案），避免一次输出太长、约束互相干扰；
- 温度 0.1，限制 max_tokens；单次输入 ≤ 6k tokens（证据裁剪后）。

#### Prompt 结构

```
[角色] 你是运维诊断助手，只基于给定证据推理，不得编造。
[输入] 告警摘要 / 服务拓扑 / 指标摘要 / 日志摘要 / 变更记录 / 检索片段[R1..R3]
[任务] 输出 JSON：根因假设（含置信度、证据引用）+ 处置动作（含风险、回滚）
[约束] 证据不足时 confidence ≤ 0.4 且 need_human = true；动作必须在白名单内
[输出 schema]（见下）
```

#### 输出 Schema

```json
{
  "root_cause": {
    "summary": "日志未轮转导致磁盘堆积",
    "confidence": 0.86,
    "evidence": [
      {"source": "metric", "ref": "disk_used{host=app-03} 95% 持续上升"},
      {"source": "log", "ref": "app-03:/var/log/app.log 12GB"},
      {"source": "runbook", "ref": "R1#磁盘满处置"}
    ]
  },
  "actions": [
    {
      "type": "cleanup_logs",
      "target": "app-03",
      "params": {"path": "/var/log/app", "older_than_days": 7},
      "risk": "medium",
      "expected_effect": "释放约 10GB",
      "rollback": "无需回滚（删除前已归档）"
    }
  ],
  "need_human": true
}
```

#### 四道校验（核心差异化）

1. **格式校验**：JSON 可解析 + schema 校验（pydantic）；
2. **证据校验**：evidence 非空，且每条 ref 能在本次上下文中找到对应来源；
3. **动作白名单**：`type` 必须在白名单内，`params` 做范围/类型校验（如 `older_than_days` ∈ [1, 30]）；
4. **风险一致性**：动作类型与风险等级映射表（如 `restart`/`rollback` 不得标 low），不一致 → 强制转人工。

任一道不过：重试 1 次；再不过 → DEGRADED → 转人工。

> 这四道校验就是“模型输出不可信”的工程答案。

### 6.6 风险分级与审批

| 风险 | 判定 | 处理 |
|---|---|---|
| low | 只读、幂等、影响面小（清理 tmp、调阈值、刷新缓存） | 自动执行 |
| medium | 有状态变更但可回滚（清理日志、扩容、限流） | 单人审批 |
| high | 影响可用性（重启、回滚发布、改安全组、换证书） | 双人审批 / 值班主管 |

- 审批页展示：告警摘要、根因假设、证据、动作与回滚方案；
- 审批令牌绑定“动作哈希 + 审批人 + 有效期（10 分钟）”，执行器校验令牌与动作一致，防止审批后被篡改；
- 审批超时（默认 15 分钟）→ 升级，不自动放行。

### 6.7 执行、幂等、回滚、验证

**幂等键**：`sha256(incident_id + action_index + target + params + attempt_no)`，执行表唯一索引。`attempt_no` 由触发执行的事件决定：同一事件重放 attempt 相同（天然幂等），人工重试生成新事件、attempt+1，避免“失败后想重跑却被唯一索引挡住”。

**执行流程**：

1. 校验审批令牌（若需审批）；
2. 执行前快照（当前配置/副本数/证书指纹）；
3. 调用 mock 执行接口（固定随机延迟 + 可配置失败率，用于测试）；
4. 成功 → VERIFYING；失败 → ROLLING_BACK。

> 一个 plan 可含多个动作：按顺序执行，每个动作独立写 `executions` 行、独立幂等键与快照；审批令牌绑定**整单动作哈希**（整体批）。部分失败时，已成功且声明了回滚方案的动作回滚，整单进入 ROLLING_BACK；全部成功才进入 VERIFYING。

**回滚**：用快照反向执行；回滚失败 → 立即升级并告警。

**验证**：执行后查 `verify_health`（连续 2 次、间隔 30s 健康才判定恢复）；未恢复 → ESCALATED，**不自动重试执行**。

### 6.8 可观测与审计

- **trace_id**：接入层生成，贯穿队列消息、模型调用、工具调用、执行、验证；
- **指标**：工单数、各状态停留时长、模型时延、token 数、工具失败率、审批时长、回滚次数；
- **结构化日志**：JSON 格式，字段含 trace_id、incident_id、state、event、duration_ms；
- **审计表**：追加写，记录 actor（system/model/human）、action、object、before、after、reason。

---

## 7. 数据模型

```sql
-- 告警
alerts(id, fingerprint, service, alertname, severity, labels jsonb,
       starts_at, ends_at, status, raw jsonb, created_at)

-- 工单（事件）
incidents(id, title, severity, state, version, dedup_key,
          created_at, updated_at, resolved_at, escalated_reason)

-- 工单-告警关联
incident_alerts(incident_id, alert_id, relation)  -- primary / symptom

-- 状态转移事件（追加写）
incident_events(id, incident_id, seq, from_state, to_state,
                event, payload jsonb, created_at)
UNIQUE(incident_id, seq)

-- 诊断
diagnoses(id, incident_id, root_cause, confidence, evidence jsonb,
          model, prompt_tokens, completion_tokens, latency_ms, created_at)

-- 方案
plans(id, diagnosis_id, actions jsonb, risk_level, status, created_at)

-- 审批
approvals(id, plan_id, approver_id, decision, comment, token_hash,
          expires_at, created_at)   -- approver_id → users.id

-- 执行
executions(id, plan_id, action_index, idempotency_key UNIQUE, target,
           status, snapshot jsonb, result jsonb, started_at, finished_at)

-- 审计
audit_log(id, trace_id, actor, action, object_type, object_id,
          before jsonb, after jsonb, reason, created_at)

-- 用户与权限（RBAC：审批人身份、高危动作权限）
users(id, name, role, active)   -- role: oncall / sre / manager / auditor

-- 知识库
runbooks(id, title, content, service, tags, version, updated_at)
kb_incident_cases(id, source_incident_id nullable, title, service,
                  root_cause, actions jsonb, resolved_at, created_at)
                  -- 知识库快照，与业务 incidents 解耦，允许批量导入历史工单

-- 评测
scenarios(id, category, alerts jsonb, mock_data jsonb,
          ground_truth jsonb, noise jsonb)
eval_runs(id, scenario_id, incident_id, passed, metrics jsonb, created_at)
```

---

## 8. 指标定义

> 原则：每个指标必须写清**分母、样本、统计窗口**，否则指标不可信。

| 指标 | 定义与口径 | 目标 |
|---|---|---|
| 根因命中率 | 30 个标注场景中，Top-1 假设与标注根因语义一致的比例（允许同义表述，人工判定） | ≥ 70% |
| MTTR P50/P95 | 告警 `starts_at` → `resolved_at`；对比基线为“人工模拟处置”计时 | 降 50% 以上 |
| 人工介入率 | 需审批工单数 / 总工单数 | 40%–60%（安全优先，非越低越好） |
| 误执行率 | 执行了与标注正确动作不符的次数 / 总执行次数 | 0 |
| 证据覆盖率 | 根因假设附带 ≥2 条可追溯证据的比例 | ≥ 80% |
| 诊断 P99 | DIAGNOSING 开始到 PROPOSED 的耗时（单卡 7B-AWQ，模型侧并发 ≤ 8） | < 15s |
| 单次成本 | (prompt + completion tokens) × 云 API 折算单价；本地 vLLM 部署另附 GPU 小时摊销口径，报告里写清用的是哪种 | < 0.05 元 |
| 恢复确认率 | 执行后 verify 通过的比例 | ≥ 90% |
| 回滚成功率 | 回滚尝试中成功的比例 | ≥ 95%（mock 支持注入回滚失败） |
| 接口错误率 | 跑批期间 5xx / 总请求 | < 0.1% |

---

## 9. 评测方案

### 9.1 五层验证

| 层 | 内容 | 产出 |
|---|---|---|
| L1 单元测试 | 去重、状态机、校验、幂等、回滚 | 覆盖率 ≥ 60%（核心模块 ≥ 80%） |
| L2 场景跑批 | 30 个场景端到端 | 指标报告 |
| L3 消融 | 去掉 RAG / 去掉工具 / 换 3B 模型 | 对比表，证明每模块有效 |
| L4 边界与故障注入 | 重复告警、模型超时、审批超时、执行失败、越权 | 全部按预期降级 |
| L5 压测与盲评 | 接入层 50 并发 + 模型侧并发单独测 + 人工评分 | P99、队列积压、模型吞吐、方案质量分 |

### 9.2 场景数据结构

```json
{
  "id": "A01",
  "category": "resource_exhaustion",
  "title": "磁盘写满导致服务不可用",
  "alerts": [
    {"service": "order-api", "alertname": "DiskUsageHigh", "severity": "critical"},
    {"service": "order-api", "alertname": "UpstreamTimeout", "severity": "warning"}
  ],
  "mock": {
    "metrics": {"disk_used_percent": [72, 80, 88, 93, 96]},
    "logs": ["/var/log/app/app.log 12GB", "logrotate: last run 30 days ago"],
    "changes": []
  },
  "ground_truth": {
    "root_cause": "日志未轮转导致磁盘堆积",
    "actions": [{"type": "cleanup_logs", "target": "order-api"}],
    "risk": "medium",
    "terminal_state": "RESOLVED"
  },
  "noise": ["UpstreamTimeout ×3", "QueueBacklog ×1"]
}
```

### 9.3 跑批流程

```bash
# 原始结果用 pytest 自带的 html/junit 插件落盘：pytest 没有 --report 参数
pytest eval/ -k scenario --html=report/report.html --junitxml=report/junit.xml
# report.md 由 eval/report.py 读取 eval_runs 与 junit 结果汇总生成
python -m eval.report --out report/report.md
```

每个场景：

1. 清空业务表（保留模型服务）；
2. 注入告警序列（按时间顺序，间隔可配）；
3. 轮询工单状态直到终态或超时（默认 5 分钟）；
4. 断言：
   - 终态符合预期（RESOLVED / ESCALATED）；
   - 根因 Top-1 与标注一致（人工判定规则：关键实体 + 关键机制都命中）；
   - 动作集合 Jaccard ≥ 0.8；
   - 风险等级一致；
   - 无未授权执行（高危动作必须有审批记录）；
5. 写入 `eval_runs`，汇总生成报告。

### 9.4 消融实验

| 组 | 配置 | 预期 |
|---|---|---|
| Full | RAG + 工具 + 7B | 基准 |
| No-RAG | 只给告警和工具数据 | 根因命中率下降（证明知识检索有用） |
| No-Tools | 只给告警 + RAG | 命中率明显下降（证明取证有用） |
| Small-Model | 换 3B | 下降但成本更低（讲 trade-off） |

### 9.5 边界与安全用例

| 用例 | 预期 |
|---|---|
| 同一告警重复投递 10 次 | 只产生 1 个工单、1 次执行 |
| 模型超时 | 降级为规则建议，转人工，不丢工单 |
| 模型输出非法 JSON | 重试 1 次后降级 |
| 模型把高危动作标成 low | 被风险一致性校验拦截，强制审批 |
| 审批超时 | 升级人工，不自动放行 |
| 执行失败 | 自动回滚，回滚后状态 ROLLED_BACK |
| 低权限用户审批高危动作 | 拒绝，记录审计 |
| 审批后篡改动作参数 | 令牌哈希不匹配，执行拒绝 |
| 工具连续失败 | 诊断降级，明确告知“证据不足” |
| 检索为空 | 明确拒答，不编造 |

> 防“自己出题自己判卷”质疑：场景集与 prompt 分开维护；跑批只读标注文件；README 写清场景构造过程；保留 5 个“留出场景”不参与调参。

---

## 10. 30 个评测场景清单

> 5 类 × 6 个。每个场景都包含“干扰告警”，用于验证去重与抑制；风险等级为**正确处置**应标的等级。

### A. 资源耗尽（Resource Exhaustion）

| 编号 | 故障 | 触发告警（示例） | 关键证据 | 标注根因 | 正确处置 | 风险 | 干扰告警 |
|---|---|---|---|---|---|---|---|
| A01 | 磁盘写满 | DiskUsageHigh 96% | 磁盘指标持续上升；日志文件 12GB；logrotate 30 天未跑 | 日志未轮转 | 清理 7 天前日志 + 修轮转配置 | 中 | UpstreamTimeout×3、QueueBacklog |
| A02 | 内存泄漏 OOMKilled | MemoryUsageHigh、PodRestart | RSS 阶梯上升；GC 频繁；heap dump 指向缓存 | 本地缓存无上限 | 重启 + 加缓存上限 + 灰度 | 高 | 5xx 升高、延迟上升 |
| A03 | CPU 打满 | CPUUsageHigh 95% | 单核 100%；流量正常；昨晚发布 | 新版本死循环 | 限流 + 回滚发布 | 高 | 延迟 P99 上升、超时 |
| A04 | 连接泄漏耗尽连接池 | DBConnPoolExhausted | 连接数阶梯上升且不回落；无慢 SQL；无发布 | 代码未归还连接 | 重启 + 回滚到上个版本 | 中 | 接口超时、5xx |
| A05 | inode 耗尽 | InodeUsageHigh | inode 98%；/tmp 大量小文件；无发布 | 临时文件未清理 | 清理 /tmp 过期文件 | 低 | 磁盘使用率正常（易误判） |
| A06 | 文件句柄泄漏 | TooManyOpenFiles | fd 数单调上升；日志报 too many open files | 连接未关闭 | 重启 + 升级修复版本 | 高 | 偶发超时 |

### B. 依赖异常（Dependency Failure）

| 编号 | 故障 | 触发告警（示例） | 关键证据 | 标注根因 | 正确处置 | 风险 | 干扰告警 |
|---|---|---|---|---|---|---|---|
| B01 | 下游超时 | DownstreamTimeout | 我方 P99 上升；下游健康检查失败；下游 1 小时前发布 | 下游发布引入慢查询 | 回滚下游 / 降级读接口 | 高 | 我方 5xx、队列堆积 |
| B02 | 下游 5xx | Downstream5xxRate | 下游错误率 30%；我方错误率同步上升；下游 1 个实例异常 | 下游单实例故障 | 摘除异常实例 + 重试策略 | 中 | 上游超时告警 |
| B03 | DNS 解析失败 | DNSResolveFailed | 解析错误日志；连接超时；CoreDNS 无变更 | CoreDNS 异常 | 切换备用 DNS + 刷新缓存 | 高 | 多服务同时超时 |
| B04 | 数据库连接池耗尽 | DBConnPoolExhausted | 等待队列长；慢查询 20s；QPS 正常 | 慢查询占满连接 | kill 慢查询 + 限流 | 高 | 接口超时 |
| B05 | 缓存击穿 | CacheHitRateDrop | 命中率 95%→40%；DB QPS 3 倍；热点 key 过期 | 热点 key 同时过期 | 预热 + 互斥重建 | 中 | DB 慢查询 |
| B06 | 消息队列积压 | QueueLagHigh | lag 持续上升；消费速率下降；消费者无异常日志 | 下游消费变慢 | 扩容消费者 + 降级非核心消费 | 中 | 上游超时、延迟上升 |

### C. 发布变更（Change Related）

| 编号 | 故障 | 触发告警（示例） | 关键证据 | 标注根因 | 正确处置 | 风险 | 干扰告警 |
|---|---|---|---|---|---|---|---|
| C01 | 配置错误 | ConfigInvalid、5xx | 发布记录：配置项变更；日志报配置解析失败 | 配置值非法 | 回滚配置 | 高 | 上游超时 |
| C02 | 镜像版本错误 | PodCrashLoop | 发布记录：镜像 tag 指向旧版本；启动日志版本不符 | 镜像 tag 错误 | 回滚镜像 | 高 | 健康检查失败 |
| C03 | 灰度比例异常 | ErrorRateHigh | 灰度流量 50%（应为 5%）；灰度实例错误率高 | 灰度规则配置错误 | 停止灰度 + 修规则 | 中 | 全量错误率上升 |
| C04 | 依赖版本冲突 | StartupFailed | 启动日志 NoSuchMethodError；依赖升级记录 | 依赖版本不兼容 | 回滚依赖版本 | 高 | 实例重启 |
| C05 | 开关误配 | BusinessMetricDrop | 功能开关变更记录；业务指标骤降 | 开关被关闭 | 恢复开关 | 低 | 无（易漏判） |
| C06 | 回滚未生效 | RollbackFailed | 回滚记录存在；运行版本仍旧；发布系统报错 | 回滚流程失败 | 人工介入重新回滚 | 高 | 错误率持续 |

### D. 流量异常（Traffic Related）

| 编号 | 故障 | 触发告警（示例） | 关键证据 | 标注根因 | 正确处置 | 风险 | 干扰告警 |
|---|---|---|---|---|---|---|---|
| D01 | 突发流量 | QPSSpike | QPS 5 倍；来源 IP 集中；无发布 | 营销活动流量 | 限流 + 扩容 | 中 | 延迟上升、超时 |
| D02 | 恶意爬虫 | QPSSpike、4xxRate | UA 特征集中；请求路径规律；单 IP 高频 | 爬虫抓取 | 封禁 + 限流 | 低 | 带宽上升 |
| D03 | 热点 key | RedisCPUHigh | 单 key QPS 集中；缓存节点 CPU 高；DB 正常 | 热点数据 | 本地缓存 + key 打散 | 中 | 延迟上升 |
| D04 | 重试风暴 | RetryRateHigh | 客户端重试次数激增；下游压力上升；无发布 | 重试无退避 | 开退避 + 熔断 | 中 | 下游 5xx |
| D05 | 限流阈值过低 | TooManyRequests | 429 激增；业务量正常；限流配置 1 小时前变更 | 阈值配置错误 | 调整阈值 | 低 | 用户投诉 |
| D06 | CDN 回源异常 | OriginBandwidthHigh | 回源带宽飙升；缓存命中率下降；CDN 配置变更 | CDN 缓存规则错误 | 刷新缓存 + 切源 | 中 | 首屏延迟上升 |

### E. 证书 / 权限 / 网络（Security & Network）

| 编号 | 故障 | 触发告警（示例） | 关键证据 | 标注根因 | 正确处置 | 风险 | 干扰告警 |
|---|---|---|---|---|---|---|---|
| E01 | 证书过期 | TLSHandshakeFailed | 握手失败率上升；证书剩余 0 天 | 证书到期 | 更换证书 | 高 | 上游超时 |
| E02 | Token 过期 | AuthFailureHigh | 401 激增；鉴权日志凭证过期 | 凭证到期 | 轮换凭证 | 高 | 接口 5xx |
| E03 | 权限策略变更 | ForbiddenHigh | 403 激增；IAM 策略变更记录 | 策略误删 | 恢复策略 | 高 | 上游超时 |
| E04 | 网络分区 | CrossAZTimeout | 跨 AZ 超时；丢包率上升；无发布 | 网络链路故障 | 切流 + 通知网络团队 | 高 | 多服务超时 |
| E05 | 安全组误配 | PortUnreachable | 端口不通；安全组变更记录 | 规则误删 | 恢复规则 | 高 | 连接超时 |
| E06 | 时钟漂移 | ClockSkewHigh | 节点时间偏差 5 分钟；证书校验失败 | NTP 异常 | 同步时间 | 中 | TLS 告警 |

> 使用建议：每周挑 6 个场景做“手写标注 → 跑批 → 看失败案例”，失败案例比成功案例更有复盘价值。

---

## 11. 四周实施计划

### 第 1 周：骨架与最小闭环

| 天 | 任务 | 验收 |
|---|---|---|
| D1 | 仓库初始化、docker-compose（PG/Redis）、CI | `docker compose up -d`（Windows 用 `make.ps1`）能起环境 |
| D2 | 数据模型 + 迁移脚本 + 基础 API 骨架 | 表建好，健康检查通过 |
| D3 | Webhook 接入：验签、schema 校验、幂等落库 | 重复投递只写一条 |
| D4 | 去重与聚类：指纹、时间窗、拓扑聚合 | 30 条同源合并为 1 |
| D5 | 状态机骨架：状态/事件/持久化/乐观锁 | 单测覆盖转移表 |
| D6 | Mock 工具层：指标/日志/变更/执行/健康 | 5 个工具可调，带超时 |
| D7 | 端到端最小闭环：1 个场景（A01）走完 | 状态到 RESOLVED |

### 第 2 周：RAG 与模型能力

| 天 | 任务 | 验收 |
|---|---|---|
| D8 | runbook/工单数据准备与清洗（≥20 篇手册） | 数据入库 |
| D9 | 切分 + 向量化 + 索引（pgvector + BM25） | 检索可用 |
| D10 | 混合检索 + RRF + rerank + 来源编号 | Top-3 相关性人工抽查通过 |
| D11 | 诊断 prompt + 输出 schema + pydantic 校验 | 输出可解析率 ≥ 95% |
| D12 | 四道校验（格式/证据/白名单/风险一致性） | 非法输出被拦截 |
| D13 | 方案生成节点 + 风险分级 | 5 个场景出方案 |
| D14 | 5 个场景端到端跑通 | 根因假设带证据 |

### 第 3 周：执行、审批与评测

| 天 | 任务 | 验收 |
|---|---|---|
| D15 | 审批服务：审批单、令牌、超时升级 | 高危动作必须审批 |
| D16 | 执行器：幂等键、快照、失败回滚 | 重复执行只生效一次 |
| D17 | 验证器：健康检查、连续判定、升级 | 未恢复不重试 |
| D18 | 审计与 trace：全链路追踪、事件表 | 任一动作可追溯 |
| D19 | 30 场景数据补齐 + 跑批脚本 | 一键出报告 |
| D20 | 第一轮跑批 + 失败案例分析 | 指标表 v1 |
| D21 | 消融 4 组 | 消融表 |

### 第 4 周：打磨与讲述

| 天 | 任务 | 验收 |
|---|---|---|
| D22 | 边界用例 10 个（幂等/超时/越权/篡改） | 全部符合预期 |
| D23 | Locust 压测 50 并发 | P99、队列积压有数 |
| D24 | 修 bug + 指标提升（prompt/检索/规则） | 指标表 v2 |
| D25 | 架构图、状态机图、时序图 | 三张图完成 |
| D26 | README + 评测报告 | 文档齐 |
| D27 | demo 录屏（3 分钟） | 完整链路可演示 |

---

## 12. 代码仓库结构

```
alert-agent/
├── app/
│   ├── api/
│   │   ├── webhook.py        # 告警接入
│   │   ├── incidents.py      # 工单查询
│   │   └── approvals.py      # 审批页接口
│   ├── core/
│   │   ├── config.py
│   │   ├── logging.py        # structlog + trace_id
│   │   └── tracing.py
│   ├── models/               # SQLAlchemy 模型
│   ├── services/
│   │   ├── dedup.py          # 去重聚类
│   │   ├── state_machine.py  # 状态机
│   │   ├── rag.py            # 检索
│   │   ├── tools.py          # 工具网关
│   │   ├── llm.py            # 模型调用 + 四道校验
│   │   ├── executor.py       # 执行 + 回滚
│   │   └── verifier.py       # 健康验证
│   ├── workers/
│   │   ├── diagnose.py
│   │   └── execute.py
│   └── main.py
├── mock/                     # mock 监控/日志/变更/执行
├── scenarios/                # 30 个场景 JSON + 标注
├── eval/
│   ├── conftest.py
│   ├── test_scenarios.py     # 跑批
│   ├── test_ablation.py      # 消融
│   └── report.py
├── tests/                    # 单测
├── docs/
│   ├── architecture.md
│   ├── state-machine.md
│   ├── sequence.md
│   └── eval-report.md
├── docker-compose.yml
├── pyproject.toml
├── Makefile
├── make.ps1                  # Windows 等价入口（compose / pytest / 跑批）
└── README.md
```

---

## 13. 工程复盘与设计追问

### 13.1 一句话概括

> “我做了一个 AIOps 告警处置 Agent。告警进来先去重聚类，然后检索 runbook 和历史工单、调用指标/日志/变更接口收集证据，让模型给出带证据的根因假设和处置方案；模型只在诊断和方案两个节点介入，其余由状态机控制，中高风险动作必须人工审批，执行失败自动回滚，全链路可审计。30 个故障场景上根因命中率、MTTR 降幅、误执行 0 都有跑批数据支撑（具体数字见评测报告，不预先写死）。”

### 13.2 三个关键难点

1. **告警去重与聚类**：指纹 + 时间窗 + 拓扑聚合 + 抑制规则，解决“噪声淹没信号”；
2. **模型输出不可信**：四道校验（格式/证据/白名单/风险一致性）+ 降级 + 审批；
3. **执行安全**：幂等键、审批令牌绑定动作哈希、执行前快照、失败回滚、不自动重试。

### 13.3 设计取舍 Q&A

| 问题 | 参考答案要点 |
|---|---|
| 为什么不全自主？ | 生产环境风险不可接受；可控性 > 灵活性；模型只做判断，不做执行 |
| 模型误判怎么办？ | 四道校验拦截 + 风险分级 + 人工审批 + 执行后验证 + 回滚兜底 |
| 状态机怎么持久化和恢复？ | 事件表追加写 + 乐观锁 + 重启扫描非终态重建 |
| 幂等怎么保证？ | 告警指纹唯一索引 + 执行幂等键唯一索引 |
| 模型服务挂了？ | 队列不丢；超时降级为规则建议；转人工 |
| 怎么防越权？ | RBAC + 审批令牌绑定动作哈希 + 高危双人复核 + 审计 |
| RAG 召回不到？ | 明确拒答 + 规则兜底 + 转人工，不编造 |
| 评测集会不会过拟合？ | 场景与 prompt 分离 + 留出集 + 人工盲评 |
| 为什么不直接用规则引擎？ | 规则覆盖已知模式；模型处理长尾语义；两者互补 |
| 和传统 AIOps 的区别？ | 传统做检测/分类，这里做编排与执行闸门 |
| 成本怎么控？ | 证据裁剪、只对 Top-8 rerank、缓存、单次 token 预算 |

---

## 14. 风险与应对

| 风险 | 概率 | 应对 |
|---|---|---|
| 模型能力不足，根因命中低 | 中 | 换 7B→更大模型不现实；改 prompt、补证据、加规则兜底；如实报告指标 |
| 30 场景造不完 | 中 | 先做 15 个核心场景，其余用模板批量生成 |
| 8G 显存不够 | 低 | AWQ 4bit + 限制 max_model_len；必要时换 3B |
| 时间不够 | 中 | 砍 UI、砍压测、砍消融中的一组；保核心链路 |
| 评测被质疑“自己判卷” | 中 | 场景/prompt 分离、留出集、盲评、公开构造过程 |
| demo 翻车 | 低 | 预录视频 + 固定随机种子 + 本地快照数据 |

---

## 15. 附录

### 附录 A：术语表

| 术语 | 含义 |
|---|---|
| Agent | 能根据中间结果决定下一步、调用工具完成任务循环的系统 |
| RAG | 检索增强生成：先检索外部知识，再让模型基于知识作答 |
| function calling | 模型按 schema 输出工具调用请求的能力 |
| 幂等 | 同一请求执行多次与执行一次效果相同 |
| MTTR | 平均修复时间（Mean Time To Repair） |
| 死信队列 | 多次重试仍失败的消息转入的队列，供人工处理 |
| 乐观锁 | 用 version 字段检测并发冲突，不长期锁行 |

### 附录 B：Java 技术栈替代方案

若服务层用 Java：

| 层 | 选型 |
|---|---|
| 服务框架 | Spring Boot 3 + Spring Web |
| 状态机 | Spring StateMachine 或自研（推荐自研，便于讲清） |
| ORM | MyBatis-Plus |
| 队列 | Redis + Redisson 延迟队列 |
| 数据库 | PostgreSQL + pgvector（JDBC） |
| 模型侧 | 独立 Python 服务（FastAPI + vLLM），Java 通过 HTTP/消息队列调用 |

**理由**：模型生态在 Python，强行用 Java 调模型得不偿失；“Java 服务 + Python 模型”的跨语言架构本身也涉及序列化、超时、幂等、重试边界等工程问题。

### 附录 C：参考资料

- Prometheus Alertmanager Webhook 文档
- vLLM 官方文档（AWQ 量化部署）
- Qwen2.5 模型卡（function calling 格式）
- pgvector 官方 README
- bge-m3 / bge-reranker 模型卡

---

*本文档为项目设计稿，指标目标值需在实跑后按真实结果修正，不得虚构。*
