"""Workflow 层：只做编排，不做 IO。

Workflow 代码会被 Temporal 重放（可能重放很多次），所以这里不能有：
随机数、当前时间、网络、文件、数据库、全局可变状态。
需要当前时间用 `workflow.now()`，需要随机用 `workflow.random()`。

`trace_id` 取 `workflow.info().workflow_id`：同一条任务的所有重试共享它，
于是工具层的幂等键在重试之间保持稳定 —— 这是"崩了接着跑、副作用不重复"的支点。
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from durable.activities import prepare_dataset_activity, run_task_activity

#: 单条任务 Activity 的兜底时限（评测任务都应在预算内收敛，这里只防挂死）
RUN_TIMEOUT = timedelta(minutes=30)
HEARTBEAT_TIMEOUT = timedelta(seconds=60)


@workflow.defn
class DutyTaskWorkflow:
    """一条工单处理任务 = 一次 Workflow 执行。"""

    @workflow.run
    async def run(self, task: dict, options: dict | None = None) -> dict:
        trace_id = workflow.info().workflow_id
        options = options or {}
        dataset = task.get("dataset") or ""

        # 1) 数据快照：可重试，重试即重置到初始态
        await workflow.execute_activity(
            prepare_dataset_activity,
            {"task": task, "trace_id": trace_id, "dataset": dataset},
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

        # 2) 真正干活：不许重置数据，靠幂等键衔接重试
        payload = {"task": task, "trace_id": trace_id, **options}
        result = await workflow.execute_activity(
            run_task_activity,
            payload,
            start_to_close_timeout=RUN_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=RetryPolicy(
                maximum_attempts=3,
                initial_interval=timedelta(seconds=1),
                backoff_coefficient=2.0,
            ),
        )
        return result