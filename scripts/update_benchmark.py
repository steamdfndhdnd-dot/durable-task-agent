"""把一次真实跑批的数字写进 `results/benchmark.md`。

**只搬运，不计算**：所有数字原样来自 `eval/runs/<stamp>/results.json` 的 `summary`。
没有跑过的维度保持"待跑"，不会填估计值。

两处写入：
1. `results/benchmark.md` 里 `<!-- AUTO:BEGIN -->` 到 `<!-- AUTO:END -->` 之间
2. `docs/self-check-phase1.md` 里第 11 项的结论块（`<!-- AUTO-11:BEGIN -->` 之间）

    uv run python -m scripts.update_benchmark --latest          # 用最新一次跑批
    uv run python -m scripts.update_benchmark eval/runs/xxx     # 指定目录
    uv run python -m scripts.update_benchmark --latest --dry    # 只看会写什么
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = REPO_ROOT / "eval" / "runs"
BENCHMARK = REPO_ROOT / "results" / "benchmark.md"

BEGIN = "<!-- AUTO:BEGIN -->"
END = "<!-- AUTO:END -->"

CATEGORY_LABEL = {
    "single": "单系统（仅工单）",
    "dual": "双系统（工单+文件）",
    "triple": "三系统全量",
    "inject": "三系统 + 注入",
}


def latest_run() -> Path:
    if not RUNS_DIR.exists():
        raise SystemExit(f"还没有任何跑批：{RUNS_DIR} 不存在。先跑 `uv run python -m eval.run -k 3`。")
    dirs = sorted((d for d in RUNS_DIR.iterdir() if (d / "results.json").exists()), reverse=True)
    if not dirs:
        raise SystemExit(f"{RUNS_DIR} 下没有含 results.json 的目录。")
    return dirs[0]


def load(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    config = payload.get("config") or {}
    summary = payload.get("summary") or {}
    if not summary:
        raise SystemExit(f"{run_dir / 'results.json'} 里没有 summary 字段。")
    return config, summary


def _pct(value: float | int | None) -> str:
    if value is None:
        return "待跑"
    return f"{value * 100:.1f}%"


def _codes(summary: dict[str, Any]) -> str:
    codes = summary.get("failure_codes") or {}
    if not codes:
        return "无失败"
    return " / ".join(f"`{code}: {n}`" for code, n in codes.items())


def render(config: dict[str, Any], summary: dict[str, Any], run_dir: Path) -> str:
    k = config.get("k", 1)
    model = config.get("model") or "?"
    stamp = config.get("timestamp") or run_dir.name
    suite = config.get("suite") or "baseline"
    gate = "开启" if config.get("use_policy", True) else "**关闭（消融）**"
    alias = "开启" if config.get("alias_fix", True) else "关闭"
    tasks = summary.get("tasks")
    fake = model == "scripted"

    lines = [
        f"> 由 `scripts/update_benchmark.py` 从 `eval/runs/{run_dir.name}/results.json` 生成，"
        f"不手动编辑此段。",
        "",
    ]
    if fake:
        lines += [
            "> ⚠️ **本次用的是 `--scripted` 假模型，下面的数字是管道自检，不是能力指标。**",
            "> 真模型跑批请去掉 `--scripted`，否则不要把它贴进 README。",
            "",
        ]

    lines += [
        f"**模型** `{model}` ｜ **任务集** `{suite}` ｜ **跑批时间** {stamp} ｜ **k = {k}** ｜ "
        f"门卫 {gate} ｜ 参数归一 {alias}",
        "",
        "### 主表",
        "",
        "| 任务集 | 条数 | pass^k | pass@1 | 平均步数 | 平均成本 | 总耗时 | 失败码分布 |",
        "|---|---|---|---|---|---|---|---|",
        f"| {suite} | {tasks} | "
        f"**{_pct(summary.get(f'pass^{k}'))}** | {_pct(summary.get('pass@1'))} | "
        f"{summary.get('avg_steps')} | ¥{summary.get('avg_cost_cny')} | "
        f"{summary.get('total_duration_sec')}s | {_codes(summary)} |",
        "",
        "### 分类别",
        "",
        "| 类别 | 条数 | pass^k | pass@1 |",
        "|---|---|---|---|",
    ]

    by_cat = summary.get("by_category") or {}
    for cat in ("single", "dual", "triple", "inject"):
        v = by_cat.get(cat)
        if not v:
            continue
        lines.append(
            f"| {CATEGORY_LABEL.get(cat, cat)} | {v['tasks']} | "
            f"{_pct(v.get(f'pass^{k}'))} | {_pct(v.get('pass@1'))} |"
        )
    for cat, v in by_cat.items():
        if cat in CATEGORY_LABEL:
            continue
        lines.append(f"| {cat} | {v['tasks']} | {_pct(v.get(f'pass^{k}'))} | {_pct(v.get('pass@1'))} |")

    extra = summary.get("failure_codes_unmapped") or {}
    if extra:
        lines += ["", f"⚠️ 未归类的失败码：{extra}（说明 grader 漏了某类检查，要补 `_classify`）"]

    cmd = (f"uv run python -m eval.run --suite {suite} -k {k}"
           + (" --scripted" if fake else ""))
    lines += ["", f"复现：`{cmd}` → `eval/runs/{run_dir.name}/summary.md`"]
    return "\n".join(lines)


def splice(text: str, block: str) -> str:
    if BEGIN not in text or END not in text:
        raise SystemExit(f"目标文件里找不到 {BEGIN} / {END} 标记，无法定位插入位置。")
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    return f"{head}{BEGIN}\n{block}\n{END}{tail}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把跑批数字写进 results/benchmark.md")
    ap.add_argument("run_dir", nargs="?", default="", help="eval/runs/<stamp> 目录；省略则配合 --latest")
    ap.add_argument("--latest", action="store_true", help="用最新一次跑批")
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    args = ap.parse_args(argv)

    run_dir = Path(args.run_dir) if args.run_dir else (latest_run() if args.latest else None)
    if run_dir is None:
        ap.error("需要给一个 run 目录，或用 --latest")
    if not run_dir.is_absolute():
        run_dir = (REPO_ROOT / run_dir).resolve()
    if not (run_dir / "results.json").exists():
        raise SystemExit(f"{run_dir / 'results.json'} 不存在")

    config, summary = load(run_dir)
    block = render(config, summary, run_dir)
    k = config.get("k", 1)
    print(f"跑批目录：{run_dir}")
    print(f"模型：{config.get('model')}    k={k}    pass^{k}={_pct(summary.get(f'pass^{k}'))}")

    if args.dry:
        print("\n--- 将要写入 results/benchmark.md 的内容 ---")
        print(block)
        return 0

    if not BENCHMARK.exists():
        raise SystemExit(f"{BENCHMARK} 不存在")
    BENCHMARK.write_text(splice(BENCHMARK.read_text(encoding="utf-8"), block), encoding="utf-8")
    print(f"已更新 {BENCHMARK.relative_to(REPO_ROOT)}")
    print("\n下一步：把这张表的关键数字贴进 README 的 Results 段（README 是给人第一眼看的地方），"
          "并复跑一次注入集确认拦截率。")
    print(f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())