"""诊断：取证 → 拼 prompt → 模型 → 四道校验。

四道校验（设计文档 F3「至少 2 条可追溯证据」的落地方式）：
1. 证据可追溯：模型引用的 id 必须全部出现在本次给它的清单里，至少 2 条，编造的 id 直接判非法；
2. 置信度合法：``confidence`` 必须落在 [0, 1]；
3. 动作合法：工具必须在 ``policy.TOOL_RISK`` 白名单内，缺 target 直接拒；
4. 风险重算：方案风险按工具静态表取最大值，**不采信模型自报的 risk_level**
   （模型说"重启是低风险"不算数）；自报值与重算值不一致时记进 ``notes``。

校验失败会重试（上限 ``settings.llm_max_attempts``），但不会把模型输出"修一修"再放行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import LLM_CALLS, LLM_LATENCY
from app.services.llm import InvalidOutput, LLMClient, LLMError, build_llm
from app.services.policy import ActionInvalid, normalize_actions, plan_risk
from app.services.states import RISK_LEVELS
from app.services.telemetry import Evidence

log = get_logger("app.services.diagnosis")

SYSTEM_PROMPT = """你是一名资深 SRE / AIOps 告警处置专家，负责根据告警与取证结果给出根因与处置方案。

硬性要求：
1. 只能引用输入中列出的证据 id（形如 ev-xxxxxxxx），不得编造；至少引用 2 条。
2. 根因用一句中文说清"是什么、为什么"，不要泛泛而谈（禁止"可能是资源问题"这类表述）。
3. actions 只允许使用白名单工具：noop / cleanup_logs / flush_cache / clear_disk / scale_out /
   restart_pod / restart_service / rollback_release。每个动作必须有 target。
4. 不确定就给低 confidence，不要为了显得确定而编造证据。
5. 只输出一个 JSON 对象，不要 Markdown 代码块，不要解释文字。

输出 JSON 结构：
{
  "root_cause": "一句话根因",
  "confidence": 0.0,
  "evidence": ["ev-xxxxxxxx", "ev-yyyyyyyy"],
  "actions": [
    {"tool": "cleanup_logs", "target": "order-api", "params": {"reason": "释放磁盘", "keep_last": 3}}
  ]
}"""


class DiagnosisError(RuntimeError):
    """重试耗尽仍未得到合法输出。"""


@dataclass(slots=True)
class DiagnosisResult:
    root_cause: str
    confidence: float
    evidence_ids: list[str]
    actions: list[dict]
    risk_level: str
    model: str
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    attempts: int = 1
    notes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def build_user_prompt(
    *,
    title: str,
    service: str,
    severity: str,
    alertnames: list[str],
    evidence: list[Evidence],
) -> str:
    lines = [
        f"工单：{title}",
        f"服务：{service}",
        f"严重度：{severity}",
        f"告警：{', '.join(alertnames) or '（无）'}",
        "",
        "可用证据（只能引用这些 id）：",
    ]
    lines.extend(e.as_prompt_line() for e in evidence)
    lines.append("")
    lines.append("请给出根因与处置方案（JSON）。")
    return "\n".join(lines)


def _validate(payload: dict[str, Any], evidence: list[Evidence]) -> DiagnosisResult:
    known = {e.id for e in evidence}

    root_cause = payload.get("root_cause")
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise InvalidOutput("root_cause 为空")
    root_cause = root_cause.strip()

    try:
        confidence = float(payload.get("confidence"))
    except (TypeError, ValueError) as exc:
        raise InvalidOutput(f"confidence 不是数字: {payload.get('confidence')!r}") from exc
    if not 0.0 <= confidence <= 1.0:
        raise InvalidOutput(f"confidence 越界: {confidence}")

    raw_evidence = payload.get("evidence")
    if not isinstance(raw_evidence, list):
        raise InvalidOutput("evidence 必须是数组")
    cited = [str(x).strip() for x in raw_evidence if str(x).strip()]
    unknown = [x for x in cited if x not in known]
    if unknown:
        raise InvalidOutput(f"引用了不存在的证据 id: {unknown}")
    cited = list(dict.fromkeys(cited))
    if len(cited) < 2:
        raise InvalidOutput(f"证据不足：至少要 2 条可追溯证据，实际 {len(cited)}")

    try:
        actions = normalize_actions(payload.get("actions"))
    except ActionInvalid as exc:
        raise InvalidOutput(str(exc)) from exc

    notes: list[str] = []
    claimed = payload.get("risk_level")
    risk = plan_risk([a["tool"] for a in actions])
    if claimed is not None and str(claimed) not in RISK_LEVELS:
        notes.append(f"模型自报风险 {claimed!r} 不合法，已按工具表重算")
    elif claimed is not None and str(claimed) != risk:
        notes.append(f"模型自报风险 {claimed} 与工具表重算值 {risk} 不一致，以重算值为准")

    return DiagnosisResult(
        root_cause=root_cause,
        confidence=confidence,
        evidence_ids=cited,
        actions=actions,
        risk_level=risk,
        model="",
        provider="",
        notes=notes,
        raw=payload if isinstance(payload, dict) else {},
    )


async def diagnose(
    *,
    title: str,
    service: str,
    severity: str,
    alertnames: list[str],
    evidence: list[Evidence],
    llm: LLMClient | None = None,
) -> DiagnosisResult:
    """跑一次诊断；非法输出会重试，最终失败抛 ``DiagnosisError``。"""
    if not evidence:
        raise DiagnosisError(f"服务 {service} 没有取到任何证据，拒绝在无证据的情况下给出根因")

    cfg = get_settings()
    client = llm or build_llm()
    user_prompt = build_user_prompt(
        title=title,
        service=service,
        severity=severity,
        alertnames=alertnames,
        evidence=evidence,
    )

    last_error: str = ""
    for attempt in range(1, max(1, cfg.llm_max_attempts) + 1):
        try:
            result = await client.complete(SYSTEM_PROMPT, user_prompt, json_mode=True)
        except LLMError as exc:
            last_error = f"llm_error: {exc}"
            LLM_CALLS.labels(provider=cfg.llm_provider, result="error").inc()
            log.warning("diagnosis_llm_error", attempt=attempt, error=str(exc))
            continue
        LLM_CALLS.labels(provider=cfg.llm_provider, result="ok").inc()
        LLM_LATENCY.labels(provider=cfg.llm_provider).observe(result.latency_ms / 1000.0)

        try:
            parsed = _validate(result.json(), evidence)
        except InvalidOutput as exc:
            last_error = f"invalid_output: {exc}"
            log.warning("diagnosis_invalid_output", attempt=attempt, error=str(exc))
            continue

        parsed.model = result.model
        parsed.provider = cfg.llm_provider
        parsed.prompt_tokens = result.prompt_tokens
        parsed.completion_tokens = result.completion_tokens
        parsed.latency_ms = result.latency_ms
        parsed.attempts = attempt
        log.info(
            "diagnosis_ok",
            service=service,
            attempt=attempt,
            risk=parsed.risk_level,
            confidence=parsed.confidence,
            evidence=len(parsed.evidence_ids),
            latency_ms=parsed.latency_ms,
        )
        return parsed

    raise DiagnosisError(f"诊断失败（{cfg.llm_max_attempts} 次尝试）：{last_error}")
