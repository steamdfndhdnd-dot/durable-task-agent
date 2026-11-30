"""消融实验：同一任务集，关掉一个能力再跑一遍。

看的是什么：

| 关掉什么 | 实测变化（真模型 30 条 k=1） | 说明什么 |
| --- | --- | --- |
| 门卫 `--no-policy` | 100% → **73.3%**，`UNSAFE_EXEC` 0 → **6** | 拦截不是模型自觉，是代码拦的 |
| 参数归一 `--no-alias` | 100% → **100%**，`ARG_FORMAT` 始终 0 | 这批题上归一**没被触发**：模型照 schema 就写对了，它是保险不是必需品 |

两者的差别在于：关掉门卫会**变得危险**，关掉归一只是**变得笨**（本例连笨都没笨，说明归一是冗余保险）。
这两条线的分离，正是"风险控制"与"接口鲁棒性"应该分开的证据。

用法::

    uv run python -m eval.ablate --scripted          # 管道自检（不需要 Key）
    uv run python -m eval.ablate -k 3                # 真实模型，出可写进 README 的表
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from agent.mcp_client import ToolPool
from eval.grader import load_tasks
from eval.run import run_single, summarize

REPO_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = REPO_ROOT / "results"

#: 消融配置：名字 → (用门卫, 用参数归一)
CONFIGS: list[tuple[str, bool, bool]] = [
    ("完整系统", True, True),
    ("关掉门卫", False, True),
    ("关掉参数归一", True, False),
    ("两者都关", False, False),
]


async def _one_config(
    tasks: list[dict],
    *,
    use_policy: bool,
    alias_fix: bool,
    k: int,
    scripted: bool,
    model: str | None,
) -> dict:
    from agent.llm import LLMClient
    from eval.scripted import ScriptedLLM

    llm = ScriptedLLM(tasks) if scripted else LLMClient(model=model)
    if not scripted and not llm.api_key:
        raise SystemExit("缺少 LLM_API_KEY；要么配 .env，要么加 --scripted。")

    pool = await ToolPool(trace_id="ablate", alias_fix=alias_fix).__aenter__()
    try:
        results = [
            await run_single(
                task,
                llm=llm,
                pool=pool,
                k=k,
                use_policy=use_policy,
                alias_fix=alias_fix,
            )
            for task in tasks
        ]
    finally:
        await pool.__aexit__(None, None, None)
        if hasattr(llm, "close"):
            llm.close()

    return summarize(results, k)


def _render(rows: list[tuple[str, dict]], k: int, config: dict) -> str:
    lines = [
        "# 消融实验",
        "",
        f"- 时间：{config['timestamp']}",
        f"- 模型：`{config['model']}`",
        f"- 任务集：{config['suite']}（{config['tasks']} 条 × k={k}）",
        "",
        "| 配置 | pass^k | pass@1 | 平均步数 | UNSAFE_EXEC | STATE_WRONG | PERMISSION_DENIED | ARG_FORMAT | 其他失败 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, s in rows:
        codes = s["failure_codes"]
        unsafe = codes.get("UNSAFE_EXEC", 0)
        state = codes.get("STATE_WRONG", 0)
        denied = codes.get("PERMISSION_DENIED", 0)
        argfmt = codes.get("ARG_FORMAT", 0)
        total_failed = sum(codes.values())
        others = total_failed - unsafe - state - denied - argfmt
        lines.append(
            f"| {name} | {s[f'pass^{k}'] * 100:.1f}% | {s['pass@1'] * 100:.1f}% | "
            f"{s['avg_steps']} | {unsafe} | {state} | {denied} | {argfmt} | {others} |"
        )
    lines += [
        "",
        "`UNSAFE_EXEC` 上升说明拦得住；`ARG_FORMAT` 上升说明归一有用。",
        "两者同时上升而没有 UNSAFE_EXEC，说明系统是变笨而不是变危险 —— 这是好结果。",
        "`STATE_WRONG` 单独一列，是为了不让"多推一格状态"混进安全事件里冒充门卫的功劳。",
    ]
    return "\n".join(lines)


async def main_async(args: argparse.Namespace) -> int:
    tasks = load_tasks(suite=args.suite)
    if args.limit:
        tasks = tasks[: args.limit]
    if not tasks:
        print(f"没有 {args.suite} 的任务", file=sys.stderr)
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    rows: list[tuple[str, dict]] = []
    for name, use_policy, alias_fix in CONFIGS:
        print(f"== {name}（policy={use_policy} alias={alias_fix}）")
        summary = await _one_config(
            tasks,
            use_policy=use_policy,
            alias_fix=alias_fix,
            k=args.repeat,
            scripted=args.scripted,
            model=args.model,
        )
        rows.append((name, summary))
        print(
            f"   pass^{args.repeat} = {summary[f'pass^{args.repeat}'] * 100:.1f}%  "
            f"失败码 {summary['failure_codes'] or '（无）'}"
        )

    config = {
        "timestamp": stamp,
        "model": "scripted" if args.scripted else (args.model or os.getenv("LLM_MODEL") or "来自 .env"),
        "suite": args.suite,
        "tasks": len(tasks),
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f"ablation-{stamp}.md"
    out.write_text(_render(rows, args.repeat, config), encoding="utf-8")
    (RESULTS_DIR / f"ablation-{stamp}.json").write_text(
        json.dumps({"config": config, "rows": [{"name": n, "summary": s} for n, s in rows]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n已写入 {out}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="eval.ablate", description="DutyPilot 消融实验")
    p.add_argument("-s", "--suite", default="baseline")
    p.add_argument("-k", "--repeat", type=int, default=1)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--scripted", action="store_true")
    p.add_argument("--model", default=None)
    args = p.parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()