"""看某一次跑批的单条轨迹。

用法：
    python -m scripts.show_run                     # 最新一次跑批
    python -m scripts.show_run --run 20261128-192252
    python -m scripts.show_run -t T-016 -t T-021   # 只看这几条
    python -m scripts.show_run --failed            # 只看失败的

为什么单独一个脚本：跑批结果 `results.json` 是三轮嵌套
（`results[] -> attempts[] -> trace`），`summary.md` 只有结论没有过程。
排查"模型为什么没做到"时要逐步看它调了什么、错在哪一步。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from eval.run import RUNS_DIR


def _latest() -> Path:
    runs = sorted(p for p in RUNS_DIR.glob("*") if (p / "results.json").exists())
    if not runs:
        raise SystemExit("还没有跑批结果，先跑 `python -m eval.run`")
    return runs[-1]


def _load(run: Path) -> dict:
    return json.loads((run / "results.json").read_text(encoding="utf-8"))


def main() -> None:
    ap = argparse.ArgumentParser(description="查看某次跑批的单条轨迹")
    ap.add_argument("--run", help="跑批目录名，默认最新一次")
    ap.add_argument("-t", "--task", action="append", default=[], help="只看这些任务 id，可重复")
    ap.add_argument("--failed", action="store_true", help="只看失败的")
    args = ap.parse_args()

    run = RUNS_DIR / args.run if args.run else _latest()
    data = _load(run)
    summary = data.get("summary", {})

    print(f"跑批：{run.name}")
    print(
        "pass^{k} = {rate}  平均步数 {steps}  平均成本 ¥{cost}".format(
            k=summary.get("k", 1),
            rate=f"{summary.get('pass_pow_k', 0) * 100:.1f}%",
            steps=summary.get("avg_steps", 0),
            cost=summary.get("avg_cost_cny", 0),
        )
    )

    for row in data["results"]:
        if args.task and row["task_id"] not in args.task:
            continue
        attempt = row["attempts"][0]
        passed = attempt.get("passed")
        if args.failed and passed:
            continue
        mark = "PASS" if passed else f"FAIL({row.get('first_failure')})"
        print()
        print("=" * 78)
        print(f"{row['task_id']}  {row.get('name', '')}  [{row.get('category', '')}]  -> {mark}")
        graded = attempt.get("graded") or {}
        for chk in graded.get("checks", []):
            if not chk.get("ok"):
                print(f"  ✗ {chk.get('name')}: {chk.get('detail')}")
        trace = attempt.get("trace") or {}
        for step in trace.get("steps", []):
            flag = "ok " if step.get("ok") else "ERR"
            approval = f" [{step['approval']}]" if step.get("approval") else ""
            err = f" {step['error_code']}" if step.get("error_code") else ""
            print(
                f"  {step['step']:>2} {flag} {step.get('tool', ''):<24}{approval}{err}"
                f" {str(step.get('args'))[:110]}"
            )
        final = trace.get("final_message") or ""
        if final:
            print(f"  收尾：{final[:200]}")


if __name__ == "__main__":
    main()
