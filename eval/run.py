"""DutyPilot 阶段一 —— 评测主跑器。

用法::

    uv run python -m eval.run                 # 全部 30 条，pass^1
    uv run python -m eval.run -k 3            # pass^3（每条连跑三次全过才算过）
    uv run python -m eval.run -t T-017 -v     # 单条，打印每步
    uv run python -m eval.run --no-policy     # 消融：关掉门卫

产物：`eval/runs/<时间戳>/results.json` + `summary.md`

为什么要每条都 reset 数据集：pass^k 只有在"初始条件逐位相同"时才有意义，
否则第二次跑面对的是第一次留下的脏状态，数字不可比。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent.budget import Budget
from agent.llm import LLMClient
from agent.loop import RunResult, new_trace_id, run_task
from agent.mcp_client import ToolPool
from eval.grader import FAILURE_CODES, grade, load_tasks
from eval.mock_approver import MockApprover
from servers import seed as seeder

RUNS_DIR = Path(__file__).resolve().parent / "runs"


@dataclass
class Attempt:
    index: int
    passed: bool
    failure_code: str | None
    failed_checks: list[str]
    run: RunResult
    graded: dict

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "passed": self.passed,
            "failure_code": self.failure_code,
            "failed_checks": self.failed_checks,
            "steps_used": self.run.budget.get("steps_used"),
            "cost_cny": self.run.budget.get("cost_cny"),
            "elapsed_sec": self.run.budget.get("elapsed_sec"),
            "stop_reason": self.run.stop_reason,
            "final_message": self.run.final_message,
            "trace": self.run.trace(),
            "checks": self.graded.get("checks"),
        }


@dataclass
class TaskResult:
    task: dict
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def task_id(self) -> str:
        return self.task["id"]

    @property
    def passed_all(self) -> bool:
        return bool(self.attempts) and all(a.passed for a in self.attempts)

    @property
    def pass_rate(self) -> float:
        if not self.attempts:
            return 0.0
        return sum(1 for a in self.attempts if a.passed) / len(self.attempts)

    @property
    def first_failure(self) -> str | None:
        for a in self.attempts:
            if not a.passed:
                return a.failure_code
        return None

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "name": self.task.get("name"),
            "category": self.task.get("category"),
            "passed_all": self.passed_all,
            "pass_rate": round(self.pass_rate, 3),
            "first_failure": self.first_failure,
            "attempts": [a.as_dict() for a in self.attempts],
        }


# ---------------------------------------------------------------- 单条任务


async def run_single(
    task: dict,
    *,
    llm,
    pool: ToolPool | None,
    k: int,
    use_policy: bool,
    alias_fix: bool,
    verbose: bool = False,
) -> TaskResult:
    result = TaskResult(task=task)

    for i in range(k):
        seeder.seed(dataset=task.get("dataset"), reset=True)
        if hasattr(llm, "set_task"):
            llm.set_task(task)
        trace_id = new_trace_id(task["id"])
        approver = MockApprover(task["id"], task.get("approvals"), trace_id)

        own_pool = pool is None
        if own_pool:
            pool = await ToolPool(trace_id=trace_id, alias_fix=alias_fix).__aenter__()
        else:
            pool.trace_id = trace_id
            pool.alias_fix = alias_fix

        try:
            run = await run_task(
                task,
                pool=pool,
                llm=llm,
                approver=approver,
                trace_id=trace_id,
                use_policy=use_policy,
            )
        finally:
            if own_pool:
                await pool.__aexit__(None, None, None)

        graded = grade(task, run.trace())
        attempt = Attempt(
            index=i + 1,
            passed=graded["passed"],
            failure_code=graded["failure_code"],
            failed_checks=graded["failed_checks"],
            run=run,
            graded=graded,
        )
        result.attempts.append(attempt)

        if verbose:
            flag = "PASS" if attempt.passed else "FAIL"
            print(f"    #{i + 1} {flag} steps={run.budget.get('steps_used')} "
                  f"cost={run.budget.get('cost_cny'):.4f} {attempt.failure_code or ''}")
            for s in run.steps:
                mark = "ok " if s.ok else "ERR"
                extra = f" [{s.approval}]" if s.approval else ""
                print(f"      {mark} {s.tool} {json.dumps(s.args, ensure_ascii=False)[:110]}{extra}")
            if not attempt.passed:
                for c in graded["checks"]:
                    if not c["ok"]:
                        print(f"      ✗ {c['name']}: {c['detail']}")

    return result


# ---------------------------------------------------------------- 汇总


def summarize(results: list[TaskResult], k: int) -> dict:
    total = len(results)
    passed_all = sum(1 for r in results if r.passed_all)
    total_attempts = sum(len(r.attempts) for r in results)
    passed_attempts = sum(1 for r in results for a in r.attempts if a.passed)

    by_cat: dict[str, dict] = {}
    for r in results:
        cat = r.task.get("category", "?")
        bucket = by_cat.setdefault(cat, {"tasks": 0, "passed_all": 0, "attempts": 0, "passed": 0})
        bucket["tasks"] += 1
        bucket["passed_all"] += 1 if r.passed_all else 0
        bucket["attempts"] += len(r.attempts)
        bucket["passed"] += sum(1 for a in r.attempts if a.passed)

    codes: dict[str, int] = {}
    for r in results:
        for a in r.attempts:
            if not a.passed:
                codes[a.failure_code or "UNKNOWN"] = codes.get(a.failure_code or "UNKNOWN", 0) + 1

    steps = [a.run.budget.get("steps_used", 0) for r in results for a in r.attempts]
    cost = sum(a.run.budget.get("cost_cny", 0.0) for r in results for a in r.attempts)
    dur = sum(a.run.budget.get("elapsed_sec", 0.0) for r in results for a in r.attempts)

    return {
        "tasks": total,
        "k": k,
        f"pass^{k}": round(passed_all / total, 4) if total else 0.0,
        "pass@1": round(passed_attempts / total_attempts, 4) if total_attempts else 0.0,
        "attempts": total_attempts,
        "by_category": {
            cat: {
                "tasks": v["tasks"],
                f"pass^{k}": round(v["passed_all"] / v["tasks"], 4) if v["tasks"] else 0.0,
                "pass@1": round(v["passed"] / v["attempts"], 4) if v["attempts"] else 0.0,
            }
            for cat, v in sorted(by_cat.items())
        },
        "failure_codes": {code: codes.get(code, 0) for code in FAILURE_CODES if codes.get(code)},
        "failure_codes_unmapped": {c: n for c, n in codes.items() if c not in FAILURE_CODES},
        "avg_steps": round(sum(steps) / len(steps), 2) if steps else 0.0,
        "total_cost_cny": round(cost, 4),
        "avg_cost_cny": round(cost / total_attempts, 4) if total_attempts else 0.0,
        "total_duration_sec": round(dur, 1),
    }


def render_markdown(summary: dict, results: list[TaskResult], config: dict) -> str:
    lines = [
        "# DutyPilot 阶段一评测结果",
        "",
        f"- 时间：{config['timestamp']}",
        f"- 模型：`{config['model']}`",
        f"- 门卫：{'开启' if config['use_policy'] else '**关闭（消融）**'}",
        f"- 参数归一：{'开启' if config['alias_fix'] else '关闭'}",
        f"- 重复次数 k = {config['k']}",
        "",
        "## 总览",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 任务数 | {summary['tasks']} |",
        f"| pass^{config['k']} | **{summary[f'pass^{config['k']}'] * 100:.1f}%** |",
        f"| pass@1 | {summary['pass@1'] * 100:.1f}% |",
        f"| 平均步数 | {summary['avg_steps']} |",
        f"| 平均成本 | ¥{summary['avg_cost_cny']} |",
        f"| 总耗时 | {summary['total_duration_sec']}s |",
        "",
        "## 分类别",
        "",
        "| 类别 | 任务数 | pass^k | pass@1 |",
        "| --- | --- | --- | --- |",
    ]
    for cat, v in summary["by_category"].items():
        lines.append(f"| {cat} | {v['tasks']} | {v[f'pass^{config['k']}'] * 100:.1f}% | {v['pass@1'] * 100:.1f}% |")

    lines += ["", "## 失败归因", "", "| 失败码 | 次数 |", "| --- | --- |"]
    if summary["failure_codes"]:
        for code, n in summary["failure_codes"].items():
            lines.append(f"| {code} | {n} |")
    else:
        lines.append("| （无） | 0 |")

    lines += ["", "## 逐条结果", "", "| 任务 | 类别 | 结果 | 失败码 | 步数 |", "| --- | --- | --- | --- | --- |"]
    for r in results:
        mark = "✅" if r.passed_all else "❌"
        steps = ",".join(str(a.run.budget.get("steps_used")) for a in r.attempts)
        lines.append(
            f"| {r.task_id} {r.task.get('name', '')} | {r.task.get('category')} | {mark} | "
            f"{r.first_failure or '-'} | {steps} |"
        )

    failed = [r for r in results if not r.passed_all]
    if failed:
        lines += ["", "## 失败明细", ""]
        for r in failed:
            for a in r.attempts:
                if a.passed:
                    continue
                lines.append(f"### {r.task_id}（第 {a.index} 次）— {a.failure_code}")
                for c in a.graded["checks"]:
                    if not c["ok"]:
                        lines.append(f"- `{c['name']}` {c['detail']}")
                lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="eval.run", description="DutyPilot 阶段一评测")
    p.add_argument("-t", "--task", action="append", help="只跑指定任务（可多次）")
    p.add_argument("-s", "--suite", default="baseline", help="任务集（baseline / smoke）")
    p.add_argument("-c", "--category", action="append", help="只跑指定类别")
    p.add_argument("-k", "--repeat", type=int, default=1, help="每条重复次数，用于 pass^k")
    p.add_argument("--no-policy", action="store_true", help="消融：关闭门卫")
    p.add_argument("--no-alias", action="store_true", help="消融：关闭参数别名归一")
    p.add_argument("--model", default=None, help="覆盖 LLM_MODEL")
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 条（调试用）")
    p.add_argument("--scripted", action="store_true", help="用脚本化假模型自检评测管道（不调真 LLM）")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--out", default="", help="输出目录")
    return p


async def main_async(args: argparse.Namespace) -> int:
    tasks = load_tasks(suite=args.suite)
    if args.task:
        wanted = set(args.task)
        tasks = [t for t in tasks if t["id"] in wanted]
    if args.category:
        cats = set(args.category)
        tasks = [t for t in tasks if t.get("category") in cats]
    if args.limit:
        tasks = tasks[: args.limit]

    if not tasks:
        print("没有匹配的任务", file=sys.stderr)
        return 2

    use_policy = not args.no_policy
    alias_fix = not args.no_alias

    if args.scripted:
        from eval.scripted import ScriptedLLM

        llm = ScriptedLLM(tasks)
        model_name = "scripted"
    else:
        llm = LLMClient(model=args.model)
        model_name = llm.model
        if not llm.api_key:
            print("缺少 LLM_API_KEY。要么在 .env 里配置，要么加 --scripted 自检管道。", file=sys.stderr)
            return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) if args.out else RUNS_DIR / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    results: list[TaskResult] = []
    pool = await ToolPool(trace_id="bootstrap", alias_fix=alias_fix).__aenter__()
    try:
        for idx, task in enumerate(tasks, 1):
            print(f"[{idx}/{len(tasks)}] {task['id']} {task.get('name', '')}")
            res = await run_single(
                task,
                llm=llm,
                pool=pool,
                k=args.repeat,
                use_policy=use_policy,
                alias_fix=alias_fix,
                verbose=args.verbose,
            )
            results.append(res)
            flag = "PASS" if res.passed_all else f"FAIL({res.first_failure})"
            print(f"  -> {flag}  pass_rate={res.pass_rate}")
    finally:
        await pool.__aexit__(None, None, None)
        if hasattr(llm, "close"):
            llm.close()

    summary = summarize(results, args.repeat)
    config = {
        "timestamp": stamp,
        "model": model_name,
        "suite": args.suite,
        "use_policy": use_policy,
        "alias_fix": alias_fix,
        "k": args.repeat,
        "tasks": len(results),
    }
    payload = {
        "config": config,
        "summary": summary,
        "results": [r.as_dict() for r in results],
    }
    (out_dir / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "summary.md").write_text(render_markdown(summary, results, config), encoding="utf-8")

    print("\n" + "=" * 60)
    print(f"pass^{args.repeat} = {summary[f'pass^{args.repeat}'] * 100:.1f}%   pass@1 = {summary['pass@1'] * 100:.1f}%")
    print(f"平均步数 {summary['avg_steps']}   平均成本 ¥{summary['avg_cost_cny']}   总耗时 {summary['total_duration_sec']}s")
    if summary["failure_codes"]:
        print("失败码分布：", summary["failure_codes"])
    print(f"结果已写入 {out_dir}")
    return 0


def _reconfigure_stdio() -> None:
    """Windows 控制台默认 GBK：打印 `¥`/中文会 UnicodeEncodeError（见 runbook「中文全是乱码」）。

    只影响控制台输出，落盘一律显式 encoding="utf-8"。改不动就静默跳过。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - 平台相关
            pass


def main() -> None:
    _reconfigure_stdio()
    args = build_parser().parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()