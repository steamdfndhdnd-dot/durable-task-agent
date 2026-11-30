"""预算守卫：步数 / 成本 / 时长。

三个上限都必须在**每步之前**检查，因为超了之后再拦已经花掉钱了。
成本按 token 估，价格可配（不同模型差一个数量级，硬编码会误导）。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


#: 元 / 百万 token（qwen-plus 量级，可用 env 覆盖）
PRICE_INPUT_PER_M = _env_float("LLM_PRICE_INPUT_PER_M", 0.8)
PRICE_OUTPUT_PER_M = _env_float("LLM_PRICE_OUTPUT_PER_M", 2.0)


@dataclass
class Budget:
    max_steps: int = 25
    max_cost_cny: float = 0.15
    max_duration_sec: int = 480

    steps_used: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    started_at: float = field(default_factory=time.monotonic)
    stop_reason: str = ""

    # ------------------------------------------------------------ 计数

    def charge(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.prompt_tokens += max(0, prompt_tokens)
        self.completion_tokens += max(0, completion_tokens)
        # 用累计 token 重算总价，避免累加漂移
        self.cost_cny = (
            self.prompt_tokens / 1_000_000 * PRICE_INPUT_PER_M
            + self.completion_tokens / 1_000_000 * PRICE_OUTPUT_PER_M
        )

    @property
    def elapsed_sec(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def steps_left(self) -> int:
        return max(0, self.max_steps - self.steps_used)

    # ------------------------------------------------------------ 判定

    def exhausted(self) -> str:
        """返回空串表示还能继续，否则返回停止原因。"""
        if self.steps_used >= self.max_steps:
            self.stop_reason = "STEPS_EXHAUSTED"
            return self.stop_reason
        if self.cost_cny > self.max_cost_cny:
            self.stop_reason = "COST_EXCEEDED"
            return self.stop_reason
        if self.elapsed_sec > self.max_duration_sec:
            self.stop_reason = "TIME_EXCEEDED"
            return self.stop_reason
        return ""

    def as_dict(self) -> dict:
        return {
            "steps_used": self.steps_used,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_cny": round(self.cost_cny, 6),
            "elapsed_sec": round(self.elapsed_sec, 2),
            "max_steps": self.max_steps,
            "max_cost_cny": self.max_cost_cny,
            "max_duration_sec": self.max_duration_sec,
            "stop_reason": self.stop_reason,
        }


def budget_from_task(task: dict) -> Budget:
    spec = task.get("budget") or {}
    return Budget(
        max_steps=int(spec.get("max_steps", os.getenv("MAX_STEPS", "25"))),
        max_cost_cny=float(spec.get("max_cost_cny", os.getenv("MAX_COST_CNY", "0.15"))),
        max_duration_sec=int(spec.get("max_duration_sec", os.getenv("MAX_DURATION_SEC", "480"))),
    )