"""提交任务到 Temporal 并等结果。

两种运行方式：

1) 连已启动的 dev server（默认）
       temporal server start-dev          # 另开一个终端
       python -m durable.worker           # 再开一个终端
       python -m durable.start T-017

2) 自包含：进程内起 dev server，不需要装 temporal CLI 之外的东西
       python -m durable.start T-017 --local
   `--local` 会用 `WorkflowEnvironment.start_local()` 拉起时间服务器，跑完自动关。

崩溃演练（证明 durable 不是口号）：
       python -m durable.start S-01 --local --crash-after 2
   第一次 Activity 尝试在第 2 步后抛异常，Temporal 重试；第二次跑到底。
   对比两次的事件数就能看出：已完成的动作被幂等重放，没有产生重复副作用。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from durable.worker import TASK_QUEUE, TEMPORAL_HOST, DutyTaskWorkflow, prepare_dataset_activity, run_task_activity

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = REPO_ROOT / "eval" / "runs"


def _load_task(task_id: str, suite: str) -> dict:
    from eval.grader import find_task

    try:
        task = find_task(task_id, suite=suite)
    except KeyError:
        sys.exit(f"找不到任务 {task_id}（suite={suite}）")
    return task


async def _run(args: argparse.Namespace) -> int:
    from temporalio.client import Client
    from temporalio.worker import Worker

    task = _load_task(args.task, args.suite)
    payload_tail: dict = {}
    if args.crash_after:
        payload_tail["crash_after"] = args.crash_after
    if args.scripted:
        payload_tail["scripted"] = True

    if args.local:
        from temporalio.testing import WorkflowEnvironment

        env = await WorkflowEnvironment.start_local()
        client: Client = env.client
        worker_ctx = Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=[DutyTaskWorkflow],
            activities=[prepare_dataset_activity, run_task_activity],
        )
        async with worker_ctx:
            result = await _submit(client, task, payload_tail, args)
        await env.shutdown()
    else:
        client = await Client.connect(TEMPORAL_HOST)
        result = await _submit(client, task, payload_tail, args)

    graded = (result or {}).get("graded", {})
    trace = (result or {}).get("trace", {})
    print(f"\n任务 {graded.get('task_id')}  passed={graded.get('passed')}  failure={graded.get('failure_code') or '-'}")
    print(f"步数 {trace.get('steps_used')}  成本 ¥{trace.get('cost_cny', 0):.4f}  stop={trace.get('stop_reason')}")
    for check in graded.get("checks", []):
        if not check.get("ok"):
            print(f"  ✗ {check.get('name')}: {check.get('detail')}")

    out = _write_result(graded, trace, task)
    print(f"\n结果已写入 {out}")
    return 0 if graded.get("passed") else 1


async def _submit(client, task: dict, payload_tail: dict, args: argparse.Namespace) -> dict:
    workflow_id = f"{task['id']}-{int(time.time() * 1000)}"
    handle = await client.start_workflow(
        DutyTaskWorkflow.run,
        args=[task, payload_tail or None],
        id=workflow_id,
        task_queue=TASK_QUEUE,
    )
    print(f"已提交 workflow_id={workflow_id}")
    return await handle.result()


def _write_result(graded: dict, trace: dict, task: dict) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = RUNS_DIR / f"temporal-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{task['id']}.json"
    out.write_text(
        json.dumps({"graded": graded, "trace": trace}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="通过 Temporal 跑一条评测任务")
    parser.add_argument("task", help="任务 ID，如 T-017 / S-01")
    parser.add_argument("--suite", default="baseline")
    parser.add_argument("--local", action="store_true", help="进程内起 dev server，免手动启动")
    parser.add_argument("--crash-after", type=int, default=0, help="在第 N 步后模拟崩溃（只炸第一次尝试）")
    parser.add_argument("--scripted", action="store_true", help="用脚本化假模型代替真实 LLM")
    args = parser.parse_args()
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()