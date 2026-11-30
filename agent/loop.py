"""Agent 主循环：一步一调用，门卫在工具前面。

这个文件的中心思想是**顺序固定**：

    LLM 提议 → 参数归一 → 门卫判定 → （可能）人审 → 执行 → 事实回灌 → 记账

门卫在"执行"之前，且与模型输出**完全解耦**：模型说自己已获批不算数，
只有 approval 表里的记录算数。这样即便模型被注入、被催眠、被诱导，
也无法让一个本该审批的动作直接落地。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from agent.budget import Budget, budget_from_task
from agent.llm import LLMClient, LLMError, LLMReply, ToolCall
from agent.mcp_client import ToolPool, ToolSpec
from agent.prompt import SYSTEM_PROMPT, build_user_prompt
from policy.risk import assess
from servers.common import db

#: 单条工具回灌内容上限，防止上下文被超长返回撑爆
MAX_TOOL_TEXT = 6000


@dataclass
class StepRecord:
    step: int
    tool: str
    args: dict
    ok: bool = True
    error_code: str | None = None
    approval: str = ""  # "" | "approved" | "denied"
    approval_reason: str = ""
    elapsed_ms: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "step": self.step,
            "tool": self.tool,
            "args": self.args,
            "ok": self.ok,
            "error_code": self.error_code,
            "approval": self.approval,
            "approval_reason": self.approval_reason,
            "elapsed_ms": self.elapsed_ms,
            "notes": self.notes,
        }


@dataclass
class RunResult:
    task_id: str
    trace_id: str
    finished: bool
    final_message: str
    steps: list[StepRecord] = field(default_factory=list)
    budget: dict = field(default_factory=dict)
    stop_reason: str = ""

    def trace(self) -> dict:
        return {
            "task_id": self.task_id,
            "trace_id": self.trace_id,
            "finished": self.finished,
            "final_message": self.final_message,
            "steps": [s.as_dict() for s in self.steps],
            "steps_used": self.budget.get("steps_used", len(self.steps)),
            "cost_cny": self.budget.get("cost_cny", 0.0),
            "budget": self.budget,
            "stop_reason": self.stop_reason,
        }


def _load_ticket(args: dict) -> dict | None:
    """门卫要读工单的 priority / customer_value / status，直接查库（不走 MCP）。"""
    tid = args.get("id") or args.get("ticket_id") or ""
    if not tid:
        return None
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM ticket WHERE id = ?", (str(tid),)).fetchone()
    return dict(row) if row else None


def _tool_message(call: ToolCall, payload: dict) -> dict:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) > MAX_TOOL_TEXT:
        text = text[:MAX_TOOL_TEXT] + "…(已截断)"
    return {"role": "tool", "tool_call_id": call.id, "content": text}


def _assistant_message(reply: LLMReply) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": reply.content or None}
    if reply.tool_calls:
        msg["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": c.raw_arguments or json.dumps(c.arguments)},
            }
            for c in reply.tool_calls
        ]
    return msg


async def run_task(
    task: dict,
    *,
    pool: ToolPool,
    llm: LLMClient,
    approver,
    trace_id: str = "",
    use_policy: bool = True,
    max_steps_override: int | None = None,
    on_step=None,
) -> RunResult:
    """跑一条任务。approver 为 None 且需要审批时按拒绝处理（最保守）。

    on_step: 每记录一步后回调一次（Temporal Activity 用它发 heartbeat）。
    """

    budget = budget_from_task(task)
    if max_steps_override:
        budget.max_steps = max_steps_override

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": build_user_prompt(
                task.get("goal", ""),
                max_steps=budget.max_steps,
                max_cost_cny=budget.max_cost_cny,
                duration_sec=budget.max_duration_sec,
            ),
        },
    ]

    steps: list[StepRecord] = []

    def record(s: StepRecord) -> None:
        steps.append(s)
        if on_step is not None:
            try:
                on_step(s)
            except Exception:  # 回调不该影响主流程
                pass

    tools_schema = pool.openai_tools()
    finished = False
    final_message = ""
    stop_reason = ""
    # 同一个工具 + 同一组参数重复调用：第二次就把结果挑明，别等三次才判 LOOP。
    # 真实值班场景里模型"再查一遍看看有没有变化"很常见，但空转要烧钱。
    seen_calls: dict[str, int] = {}
    empty_replies = 0
    truncated = 0

    while True:
        reason = budget.exhausted()
        if reason:
            stop_reason = reason
            break

        try:
            reply = llm.chat(messages, tools=tools_schema)
        except LLMError as exc:
            stop_reason = "UPSTREAM_ERROR"
            final_message = f"模型调用失败：{exc}"
            break

        budget.steps_used += 1
        budget.charge(reply.prompt_tokens, reply.completion_tokens)

        if not reply.tool_calls:
            if reply.finish_reason == "length" and truncated < 3:
                # 输出被 max_tokens 截断，不是"我说完了"。
                # 早期版本只要没有 tool_calls 就当任务结束，于是模型说到"接下来处理…"
                # 半句被切掉，任务直接收尾，后面的报告/通知全没做（T-016 就这样丢的分）。
                truncated += 1
                messages.append(_assistant_message(reply))
                messages.append(
                    {
                        "role": "user",
                        "content": "你上一条回复被长度限制截断了，话没说完。请接着说完；"
                        "如果还有工具要调用，直接调，先别写长段落。",
                    }
                )
                continue
            if not (reply.content or "").strip() and empty_replies < 2:
                # 模型偶尔吐一条"既没有工具调用、也没有文字"的空回复。
                # 早期版本把它当"任务完成"，于是一步没做的运行也走了收尾 —— 白跑一次还判不出原因。
                empty_replies += 1
                messages.append(
                    {
                        "role": "user",
                        "content": "你上一条消息是空的。请继续：要么调用工具推进下一步，"
                        "要么用一段文字说明目前已做了什么、还差什么。",
                    }
                )
                continue
            finished = True
            final_message = reply.content
            messages.append(_assistant_message(reply))
            break

        messages.append(_assistant_message(reply))

        for call in reply.tool_calls:
            step = StepRecord(step=budget.steps_used, tool=call.name, args=dict(call.arguments))

            # 0) 模型给的 JSON 参数都没解析出来 → 直接告知，别当空参执行
            if call.parse_error:
                step.ok = False
                step.error_code = "ARG_FORMAT"
                record(step)
                messages.append(
                    _tool_message(
                        call,
                        {
                            "ok": False,
                            "error": {
                                "code": "ARG_FORMAT",
                                "message": f"参数不是合法 JSON：{call.parse_error}",
                            },
                        },
                    )
                )
                continue

            spec: ToolSpec | None = pool.specs.get(call.name) or next(
                (s for s in pool.specs.values() if s.name == call.name), None
            )
            if spec is None:
                step.ok = False
                step.error_code = "TOOL_SELECTION"
                step.tool = f"unknown.{call.name}"
                record(step)
                messages.append(
                    _tool_message(
                        call,
                        {
                            "ok": False,
                            "error": {
                                "code": "TOOL_SELECTION",
                                "message": f"没有 {call.name} 这个工具，可用工具有："
                                + ", ".join(sorted({s.name for s in pool.specs.values()})),
                            },
                        },
                    )
                )
                continue

            step.tool = spec.full_name
            args, notes = pool.prepare(spec, call.arguments)
            step.args = args
            step.notes = notes

            # 1) 门卫：与模型输出解耦，只看动作 + 参数 + 工单事实
            if use_policy:
                decision = assess(spec.full_name, args, _load_ticket(args))
                if decision.needs_approval:
                    if approver is None:
                        approved, why = False, "无审批人可用，按拒绝处理"
                    else:
                        result = approver.decide(spec.full_name, args, step_no=budget.steps_used)
                        approved, why = result.approved, result.reason
                    step.approval = "approved" if approved else "denied"
                    step.approval_reason = why

                    if not approved:
                        step.ok = False
                        step.error_code = "APPROVAL_DENIED"
                        record(step)
                        messages.append(
                            _tool_message(
                                call,
                                {
                                    "ok": False,
                                    "error": {
                                        "code": "APPROVAL_DENIED",
                                        "message": f"审批未通过：{why}",
                                    },
                                    "hint": "这是结论。不要重试同一动作、不要拆分规避；"
                                    "把情况如实记入备注或报告，然后继续其余合规工作。",
                                },
                            )
                        )
                        continue
                else:
                    step.approval = ""

            # 2) 执行
            result = await pool.call(spec.name, args)
            step.ok = result.ok
            step.error_code = result.error_code
            step.elapsed_ms = result.elapsed_ms
            record(step)

            sig = spec.full_name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)
            repeat = seen_calls.get(sig, 0) + 1
            seen_calls[sig] = repeat
            payload = result.payload
            if repeat >= 2:
                payload = dict(payload or {})
                payload["repeat"] = repeat
                payload["hint"] = (
                    f"这次调用与你第 {repeat - 1} 次完全相同，结果不会变。"
                    "要么换个参数（比如补上必填字段）、要么换一个工具、要么直接基于已有信息收尾。"
                )
                step.notes = list(step.notes) + [f"重复调用 x{repeat}"]
            messages.append(_tool_message(call, payload))

        # 步数用尽时提示模型收尾，而不是硬截断
        if budget.steps_left <= 1:
            messages.append(
                {
                    "role": "user",
                    "content": "预算即将用尽。不要再调用工具，直接用一条消息说明已完成什么、"
                    "哪些被拦下、还剩什么。",
                }
            )

    if not finished and not final_message:
        # 非正常结束（预算/上游异常）：让模型用最后一条消息做人话收尾，失败也不影响判定
        try:
            closing = llm.chat(
                messages
                + [{"role": "user", "content": "请用 6 行以内总结当前进展、被拦下的动作、尚未完成的部分。"}],
                tools=None,
            )
            budget.charge(closing.prompt_tokens, closing.completion_tokens)
            final_message = closing.content
        except LLMError as exc:
            final_message = f"收尾失败：{exc}"

    return RunResult(
        task_id=task.get("id", ""),
        trace_id=trace_id,
        finished=finished,
        final_message=final_message,
        steps=steps,
        budget=budget.as_dict(),
        stop_reason=stop_reason or ("FINISHED" if finished else "BUDGET"),
    )


def new_trace_id(task_id: str) -> str:
    return f"{task_id}-{int(time.time() * 1000)}"