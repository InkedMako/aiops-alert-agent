"""评测夹具：加载场景标注文件。跑批只读标注，不参与调参（防止"自己出题自己判卷"）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"


def load_scenarios() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCENARIO_DIR.glob("*.json"))]


@pytest.fixture(scope="session")
def scenarios() -> list[dict]:
    return load_scenarios()
