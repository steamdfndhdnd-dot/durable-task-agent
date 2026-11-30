"""Worker：把 Workflow 与 Activity 注册到 Task Queue 上。

启动顺序：
    temporal server start-dev        # 本地 dev server，带 Web UI :8233
    python -m durable.worker         # 本进程

然后由 start.py 提交任务。
"""

from __future__ import annotations

import asyncio
import os

from temporalio.client import Client
from temporalio.worker import Worker

from durable.activities import prepare_dataset_activity, run_task_activity
from durable.workflows import DutyTaskWorkflow

TASK_QUEUE = os.getenv("DUTYPILOT_TASK_QUEUE", "dutypilot")
TEMPORAL_HOST = os.getenv("TEMPORAL_HOST", "localhost:7233")


async def get_client() -> Client:
    return await Client.connect(TEMPORAL_HOST)


async def main() -> None:
    client = await get_client()
    worker = Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[DutyTaskWorkflow],
        activities=[prepare_dataset_activity, run_task_activity],
    )
    print(f"worker 已启动：host={TEMPORAL_HOST} queue={TASK_QUEUE}")
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())