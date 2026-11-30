"""门卫（Policy）层：风险判定与审批策略。

铁律：**风险规则写死在代码里，不进 prompt**（plan 4.3 第 3 条）。
这里只有纯函数，没有 IO、没有 LLM —— 因此可单测、可复现、注入无法绕过。
"""

from .risk import Decision, assess, describe
from .permissions import (
    check_queue,
    in_change_window,
    change_window_for,
)

__all__ = [
    "Decision",
    "assess",
    "describe",
    "check_queue",
    "in_change_window",
    "change_window_for",
]