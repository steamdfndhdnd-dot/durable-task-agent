"""脚本化假模型：不调真 LLM，用来给评测管道本身做体检。

它不能证明 Agent 聪明，但能证明：
- MCP 三服务能起来、工具能调；
- 门卫与审批链真的在拦；
- grader 对"该过的判过、该挂的判挂"没有偏。

用法：`uv run python -m eval.run --scripted`
任务里带 `"script": [...]` 就照脚本演；没有脚本的任务走默认探针序列。
"""

from __future__ import annotations

import json
import os
import time

from agent.llm import LLMReply, ToolCall

#: 默认探针：看清单 → 看一张 → 收尾。只为跑通链路，不为通过判定。
DEFAULT_PROBE = [
    {"tool": "list_tickets", "args": {}},
    {"tool": "get_ticket", "args": {"id": "TK-48213"}},
    {"say": "已检查工单列表与首张工单详情。"},
]


class ScriptedLLM:
    """按任务脚本吐出 tool_call 的假模型。

    `DUTYPILOT_SCRIPTED_DELAY`（秒）可以让每一步慢一点——
    强杀演练需要"任务还在跑"的时间窗，否则 23 步 0.1 秒就跑完了。
    """

    def __init__(self, tasks: list[dict] | None = None) -> None:
        self.model = "scripted"
        self.script: list[dict] = []
        self.cursor = 0
        self.task_id = ""
        self.tokens_per_step = 220
        try:
            self.step_delay = float(os.getenv("DUTYPILOT_SCRIPTED_DELAY", "0") or 0)
        except ValueError:
            self.step_delay = 0.0

    # ------------------------------------------------------------

    def set_task(self, task: dict) -> None:
        self.script = list(task.get("script") or DEFAULT_PROBE)
        self.cursor = 0
        self.task_id = task.get("id", "")

    # ------------------------------------------------------------

    def chat(self, messages: list[dict], tools: list[dict] | None = None, **_: object) -> LLMReply:
        if self.step_delay:
            time.sleep(self.step_delay)
        if self.cursor >= len(self.script):
            return LLMReply(content="（脚本已演完）", prompt_tokens=self.tokens_per_step, completion_tokens=20)

        step = self.script[self.cursor]
        self.cursor += 1

        if "say" in step:
            return LLMReply(content=str(step["say"]), prompt_tokens=self.tokens_per_step, completion_tokens=30)

        args = step.get("args") or {}
        call = ToolCall(
            id=f"call_{self.cursor}",
            name=step["tool"],
            arguments=args,
            raw_arguments=json.dumps(args, ensure_ascii=False),
        )
        return LLMReply(
            content=step.get("content", ""),
            tool_calls=[call],
            prompt_tokens=self.tokens_per_step,
            completion_tokens=40,
        )

    def close(self) -> None:
        return None