"""Activity 层：所有真实 IO 都在这里，因此可以重试。

两条 Activity 组成一个任务的执行：
1. `prepare_dataset_activity` —— 装数据快照（每个 task 前重置数据集，保证 pass^k 可比）；
2. `run_task_activity` —— 起 MCP 子进程、跑 Agent 循环、落库、评分。

注意 1 和 2 的重试语义不同：1 重试会重置数据（幂等，安全）；2 重试**不能**重置数据，
否则前面已落库的进展全丢，只剩幂等键兜底。
"""

from __future__ import annotations

from temporalio import activity

from agent.llm import LLMClient
from agent.loop import run_task
from agent.mcp_client import ToolPool
from eval.grader import grade
from eval.mock_approver import MockApprover
from servers import seed as seeder


@activity.defn
async def prepare_dataset_activity(payload: dict) -> dict:
    """把工单/知识库/日历重置成该任务的初始快照。可安全重试。"""
    task = payload["task"]
    dataset = task.get("dataset") or ""
    counts = seeder.seed(dataset=dataset or None, reset=True)
    activity.logger.info("dataset ready: dataset=%s counts=%s", dataset, counts)
    return {"dataset": dataset, "counts": counts}


@activity.defn
async def run_task_activity(payload: dict) -> dict:
    """跑一次完整的 agent 任务，返回 trace 与评分。"""
    task = payload["task"]
    trace_id = payload["trace_id"]
    approvals = task.get("approvals") or {}

    approver = MockApprover(task_id=task.get("id", ""), spec=approvals, trace_id=trace_id)

    if payload.get("scripted"):
        # 没有真实 API Key 时用脚本化假模型，验证"持久化 + 幂等"这条链路本身
        from eval.scripted import ScriptedLLM

        llm = ScriptedLLM([task])
        llm.set_task(task)
    else:
        llm = LLMClient()

    crash_after = payload.get("crash_after") or 0

    try:
        attempt = activity.info().attempt
    except Exception:
        attempt = 1

    def on_step(step) -> None:
        # 每步 heartbeat 一次：Activity 卡住时 Temporal 才能判定超时并重试
        try:
            activity.heartbeat({"step": step.step, "tool": step.tool})
        except Exception:  # 本地直接调用（不在 Activity 上下文）时无副作用
            pass
        # 崩溃演练：只在第一次尝试时炸，验证重试后已完成的副作用不会重复
        if crash_after and attempt == 1 and step.step >= crash_after:
            raise RuntimeError(f"模拟崩溃：第 {step.step} 步之后（attempt=1）")

    try:
        async with ToolPool(trace_id=trace_id) as pool:
            run = await run_task(
                task,
                pool=pool,
                llm=llm,
                approver=approver,
                trace_id=trace_id,
                on_step=on_step,
            )
    finally:
        llm.close()

    trace = run.trace()
    graded = grade(task, trace)
    activity.logger.info(
        "task done: %s passed=%s failure=%s steps=%s",
        graded.get("task_id"),
        graded.get("passed"),
        graded.get("failure_code"),
        trace.get("steps_used"),
    )
    return {"trace": trace, "graded": graded}