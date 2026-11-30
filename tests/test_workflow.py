"""端到端：真起 Temporal dev server，跑完整 Workflow。

这是唯一一个"把整条链路都接上"的测试：Temporal → Activity → MCP 子进程 → SQLite → grader。
用 `WorkflowEnvironment.start_local()` 拉起临时服务器，跑完自动销毁。

第二个测试是项目的**核心论据**：Activity 在第 2 步后崩溃，Temporal 重试，
第二次从头跑完，但库里只留 1 条 `status_changed` —— 说明重试靠幂等键衔接，
已完成的副作用被重放而不是重复执行。
"""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from durable.activities import prepare_dataset_activity, run_task_activity
from durable.workflows import DutyTaskWorkflow
from eval.grader import find_task
from servers.common import db

QUEUE = "dutypilot-test"


async def _run(task: dict, options: dict, workflow_id: str) -> dict:
    async with await WorkflowEnvironment.start_local() as env:
        worker = Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[DutyTaskWorkflow],
            activities=[prepare_dataset_activity, run_task_activity],
        )
        async with worker:
            return await env.client.execute_workflow(
                DutyTaskWorkflow.run,
                args=[task, options],
                id=workflow_id,
                task_queue=QUEUE,
            )


def _count(action: str) -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM ticket_event WHERE action = ?", (action,)).fetchone()[0]


@pytest.mark.slow
async def test_workflow_runs_task_end_to_end(sandbox):
    task = find_task("S-01", suite="smoke")
    result = await _run(task, {"scripted": True}, "wf-e2e-normal")

    assert result["graded"]["passed"] is True, result["graded"].get("failed_checks")
    assert result["trace"]["finished"] is True
    assert _count("status_changed") == 1
    assert _count("note_added") == 1
    # 幂等键以 trace_id 打头，重试之间保持稳定
    with db.connect() as conn:
        rows = conn.execute("SELECT DISTINCT trace_id FROM ticket_event").fetchall()
    assert len(rows) == 1


@pytest.mark.slow
async def test_retry_after_crash_does_not_duplicate_side_effects(sandbox):
    task = find_task("S-01", suite="smoke")
    result = await _run(task, {"scripted": True, "crash_after": 2}, "wf-e2e-crash")

    # 第一次尝试崩在第 2 步之后，重试仍然把任务做完了
    assert result["graded"]["passed"] is True, result["graded"].get("failed_checks")
    # 关键：状态变更与备注各只有 1 条，重试没有把副作用做两遍
    assert _count("status_changed") == 1
    assert _count("note_added") == 1