"""状态机单测：转移表自洽性 + 终态不可再转移。"""

from __future__ import annotations

import pytest

from app.services.states import (
    NON_TERMINAL_STATES,
    STATES,
    TERMINAL_STATES,
    TRANSITIONS,
    is_valid_transition,
    target_state,
)


def test_every_referenced_state_is_defined() -> None:
    for t in TRANSITIONS:
        assert t.to_state in STATES, f"未定义的目标状态: {t.to_state}"
        if t.from_state != "*":
            assert t.from_state in STATES, f"未定义的来源状态: {t.from_state}"


def test_terminal_states_have_no_outgoing_transition() -> None:
    for t in TRANSITIONS:
        if t.from_state == "*":
            continue
        assert t.from_state not in TERMINAL_STATES, f"终态 {t.from_state} 不应有出边"


def test_partition_of_states() -> None:
    assert TERMINAL_STATES | NON_TERMINAL_STATES == set(STATES)
    assert not (TERMINAL_STATES & NON_TERMINAL_STATES)


@pytest.mark.parametrize(
    ("from_state", "event", "expected"),
    [
        ("RECEIVED", "alert_received", "DEDUPED"),
        ("DEDUPED", "dedup_done", "DIAGNOSING"),
        ("DIAGNOSING", "diagnosis_ok", "PROPOSED"),
        ("DIAGNOSING", "model_timeout/invalid_output", "DEGRADED"),
        ("DEGRADED", "escalate", "ESCALATED"),
        ("PROPOSED", "risk_low", "EXECUTING"),
        ("PROPOSED", "risk_medium_or_high", "AWAITING_APPROVAL"),
        ("AWAITING_APPROVAL", "approved", "EXECUTING"),
        ("AWAITING_APPROVAL", "rejected_or_timeout", "ESCALATED"),
        ("EXECUTING", "exec_ok", "VERIFYING"),
        ("EXECUTING", "exec_fail", "ROLLING_BACK"),
        ("VERIFYING", "healthy", "RESOLVED"),
        ("VERIFYING", "not_healthy", "ESCALATED"),
        ("ROLLING_BACK", "rollback_ok", "ROLLED_BACK"),
        ("ROLLING_BACK", "rollback_fail", "ESCALATED"),
    ],
)
def test_documented_transitions(from_state: str, event: str, expected: str) -> None:
    assert target_state(from_state, event) == expected


def test_wildcard_transitions_apply_to_non_terminal_only() -> None:
    assert target_state("DIAGNOSING", "manual_takeover") == "ESCALATED"
    assert target_state("EXECUTING", "alerts_resolved") == "RESOLVED"
    assert target_state("RESOLVED", "manual_takeover") is None


def test_unknown_event_is_rejected() -> None:
    assert target_state("RECEIVED", "nope") is None
    assert is_valid_transition("RECEIVED", "alert_received")
    assert not is_valid_transition("RECEIVED", "approved")
