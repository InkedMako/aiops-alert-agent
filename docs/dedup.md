# 告警接入与去重（P4）：决策、实现与验证

## 1. 当初定的规则（设计文档 6.1）

| # | 决定 |
| --- | --- |
| 1 | 指纹 = `sha256([service, alertname, sorted(稳定标签)])`，**不含时间** |
| 2 | 稳定维度只用 `service / cluster / instance`，**不要 pod 哈希和 job** |
| 3 | 300s **滑动窗口**，不是 `floor(ts/300)` 固定桶 |
| 4 | 三层去重：指纹级 → 时间窗级（**同服务同指标族**）→ 拓扑级（`symptom_of` 配置） |
| 5 | **抑制**：A 是 B 的已知症状时，B 触发抑制 A 的独立工单 |
| 6 | 恢复：`resolved` 按 key 匹配回填 `status/ends_at`；全部恢复且无执行动作 → `RESOLVED` |
| 7 | 输出：一个 incident + 主告警 + 关联告警 + 拓扑上下文 |

## 2. 之前代码和规则的偏差（本次修的）

| 偏差 | 修法 |
| --- | --- |
| 指纹里包含 `job` | 从 `STABLE_LABEL_KEYS` 移除（`pod/job/container` 一律不进指纹） |
| 时间窗级没有"同指标族"限制 | 新增 `alerts.family` 列 + `clustering.metric_family()`；合并要求同服务 + 同族 |
| 拓扑级、抑制规则完全没做 | `config/topology.yaml` + `config/symptom_of.yaml` + `clustering.suppressed_by/upstream_of` |
| 告警重复投递会重复落行 | `repo.find_active_alert()`：同指纹 + firing 直接复用已有行，决策里标 `duplicate_alert=true` |
| 同指纹并发创建工单会写两张 | 部分唯一索引 `uq_incidents_open_dedup`（只约束"未终结"的工单）+ `create_incident_or_get()` 冲突后并入 |
| `resolved` 忽略 `endsAt` | 优先用 Alertmanager 给的 `endsAt`，缺失才回退到当前时间 |
| 重复合并同一对 (工单, 告警) 报主键冲突 | `link_alert` 改成 `ON CONFLICT DO NOTHING` |

## 3. 聚合规则（现在的行为）

```
同一条告警重复投递
  └─ 复用 alerts 行，只记一条 alert_merged 事件（duplicate_alert=true）

同一指纹、窗口内有未终结工单
  └─ 并入该工单（合并为关联告警）

同服务 + 同指标族、窗口内有未终结工单
  └─ 并入（例如"磁盘将满"+"写盘失败"都属 disk 族）

同服务但不同指标族（disk vs cert）
  └─ 不合并，各开一张（避免"磁盘满"掩盖"证书快过期"）

症状告警 + 同服务根因告警同批出现（config/symptom_of.yaml）
  └─ 症状并入根因工单，决策里 suppressed=true

下游服务告警 + 上游服务已有工单（config/topology.yaml）
  └─ 并入上游工单（拓扑级），reason 标"拓扑级"

全都不满足
  └─ 新建工单，状态机 RECEIVED → DEDUPED → DIAGNOSING
```

指标族映射见 `clustering._FAMILY_RULES`（disk / memory / cpu / network / db / queue / cert / change），
归不进去的告警自成一族 —— 等价于"不与其他告警合并"，这是保守且安全的选择。

## 4. 实测（2026-12-01，真实 HTTP + 真实数据库）

| 场景 | 结果 |
| --- | --- |
| 同一条告警连续投递两次 | 第 1 次 `create`；第 2 次 `merge` + `duplicate_alert=true`；`alerts` 表仍只有 **1 行** |
| `DiskUsageHigh` + `UpstreamTimeout`（同服务） | `create` + `merge(suppressed=true)`，同一张工单（抑制生效） |
| `DiskUsageHigh` + `CertExpiringSoon`（同服务不同族） | 两个 `create`，**两张工单**（不误并） |
| 单测 | `tests/test_clustering.py` 5 个 + `tests/test_pipeline.py` 9 个（含并发唯一、重复投递、拓扑） |

## 5. 配置怎么改

- `config/symptom_of.yaml`：`症状告警名: 根因告警名`，只对**同一服务**生效；
- `config/topology.yaml`：`下游服务: [上游服务...]`，真实环境换成 CMDB 导出。

两个文件都是进程内 `lru_cache` 加载，改完重启服务即可。

## 6. 还没做的

- `groupKey` 只记录未用于聚合（Alertmanager 的分组语义目前由服务+族+指纹替代）；
- 拓扑配置是 mock，且只支持一层上游（多级依赖需要递归 + 环路检测）；
- 没有"告警风暴抑制窗口"（同一根因在噪声期内的重复告警仍会写事件，只是不新建单）。
