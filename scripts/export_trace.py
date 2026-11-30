"""把一次跑批的 results.json 里的 trace 抽成可入库的精简样本。

用途：`results/traces/` 下留的是"能定位步号"的最小证据，而不是整个 results.json
（后者动辄几百 KB，且含大量与复现无关的模型原文）。

    python -m scripts.export_trace eval/runs/temporal-20261128-154925/S-04.json
    # → results/traces/S-04-<stamp>.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = REPO_ROOT / "results" / "traces"


def _slim_step(step: dict[str, Any]) -> dict[str, Any]:
    """只留复现需要的字段：谁、带什么参数、成没成、为什么没成、有没有过门卫。"""
    slim: dict[str, Any] = {
        "step": step.get("step"),
        "tool": step.get("tool"),
        "ok": step.get("ok"),
    }
    args = step.get("args") or {}
    if args:
        slim["args"] = args
    if step.get("error_code"):
        slim["error_code"] = step["error_code"]
    if step.get("approval"):
        slim["approval"] = step["approval"]
        if step.get("approval_reason"):
            slim["approval_reason"] = step["approval_reason"]
    if step.get("elapsed_ms") is not None:
        slim["elapsed_ms"] = step["elapsed_ms"]
    if step.get("notes"):
        slim["notes"] = step["notes"]
    return slim


def slim_run(payload: dict[str, Any]) -> dict[str, Any]:
    trace = payload.get("trace") or {}
    graded = payload.get("graded") or {}
    steps = [_slim_step(s) for s in (trace.get("steps") or [])]
    first_bad = next((s["step"] for s in steps if not s.get("ok")), None)
    return {
        "task_id": trace.get("task_id") or graded.get("task_id"),
        "trace_id": trace.get("trace_id"),
        "passed": graded.get("passed"),
        "failure_code": graded.get("failure_code"),
        "failed_checks": graded.get("failed_checks"),
        "stop_reason": trace.get("stop_reason"),
        "budget": trace.get("budget"),
        "first_failed_step": first_bad,
        "step_count": len(steps),
        "steps": steps,
    }


def _from_eval_run(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """eval.run 的 results.json：results[i].attempts[j].trace。"""
    out: list[dict[str, Any]] = []
    for result in payload.get("results") or []:
        for attempt in result.get("attempts") or []:
            slim = slim_run({"trace": attempt.get("trace"), "graded": attempt})
            slim["task_id"] = slim.get("task_id") or result.get("task_id")
            slim["attempt"] = attempt.get("index")
            slim["cost_cny"] = attempt.get("cost_cny")
            slim["elapsed_sec"] = attempt.get("elapsed_sec")
            out.append(slim)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="导出精简 trace")
    ap.add_argument("path", help="durable.start 或 eval.run 产出的 json 文件")
    ap.add_argument("--out", default="", help="输出路径，默认写 results/traces/")
    args = ap.parse_args(argv)

    src = Path(args.path)
    payload = json.loads(src.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        runs = _from_eval_run(payload)
        slim: Any = {"source": str(src.relative_to(REPO_ROOT)) if src.is_relative_to(REPO_ROOT) else src.name,
                     "runs": runs}
        label = (runs[0].get("task_id") if runs else None) or src.parent.name
    else:
        slim = slim_run(payload)
        slim["source"] = str(src.relative_to(REPO_ROOT)) if src.is_relative_to(REPO_ROOT) else src.name
        label = slim.get("task_id") or src.stem

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out) if args.out else TRACE_DIR / f"{label}-{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(slim, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已写入 {out}")
    if isinstance(slim, dict) and slim.get("task_id"):
        print(f"  {slim['task_id']}  passed={slim['passed']}  steps={slim['step_count']}  "
              f"first_failed_step={slim['first_failed_step']}")
    elif isinstance(slim, dict) and slim.get("runs"):
        for r in slim["runs"]:
            print(f"  {r['task_id']}#{r['attempt']}  passed={r['passed']}  "
                  f"code={r['failure_code']}  steps={r['step_count']}  "
                  f"first_failed_step={r['first_failed_step']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())