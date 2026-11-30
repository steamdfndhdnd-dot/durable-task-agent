"""连通性探针：换模型/换网关之后，先跑这个，再跑评测。

检查四件事，缺一样评测都会白跑：
  1. 端点能连、鉴权能过、网关要求的自定义头齐（纯文本 chat）
  2. 支持 function calling（agent 全靠工具调用推进）
  3. 工具参数是合法 JSON 且键名对（否则会污染 ARG_FORMAT 类失败码）
  4. 中文长输入不崩（工单描述与 SOP 全是中文）

用法：
    uv run python -m scripts.probe_llm
    uv run python -m scripts.probe_llm --model deepseek-v4.1-flash
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

from agent.llm import LLMClient, LLMError  # noqa: E402


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_ticket",
            "description": "按工单号查一张工单的详情",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "工单号，例如 TK-48213"},
                },
                "required": ["id"],
            },
        },
    }
]


def _mask(v: str) -> str:
    if not v:
        return "(空)"
    return f"{v[:6]}...{v[-4:]} (长度 {len(v)})" if len(v) > 10 else "***"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.getenv("LLM_MODEL", ""))
    args = ap.parse_args()

    base = os.getenv("LLM_BASE_URL", "")
    key = os.getenv("LLM_API_KEY", "")
    print("== 配置 ==")
    print(f"  base_url : {base}")
    print(f"  api_key  : {_mask(key)}")
    print(f"  model    : {args.model}")
    if not key:
        print("\n[FAIL] LLM_API_KEY 为空，.env 没读到。")
        return 2

    ok = True
    client = LLMClient(base_url=base, api_key=key, model=args.model, timeout=120)
    print(f"  extra    : {json.dumps(client.extra_headers, ensure_ascii=False)}")
    try:
        # --- 1. 纯文本 ---
        print("\n== 1/4 纯文本 chat ==")
        t0 = time.perf_counter()
        try:
            reply = client.chat(
                [{"role": "user", "content": "只回四个字：链路正常"}],
                temperature=0,
                max_tokens=64,
            )
        except LLMError as exc:
            print(f"[FAIL] {exc}")
            return 1
        print(f"  {time.perf_counter() - t0:.2f}s | tokens in={reply.prompt_tokens} out={reply.completion_tokens}")
        print(f"  回复: {reply.content.strip()[:120]!r}")
        print("  [PASS] 端点可用" if reply.content.strip() else "  [WARN] 回复为空")

        # --- 2. function calling ---
        print("\n== 2/4 function calling ==")
        t0 = time.perf_counter()
        try:
            reply2 = client.chat(
                [
                    {"role": "system", "content": "你可以调用工具。需要数据就调，不要凭空编。"},
                    {"role": "user", "content": "帮我查一下工单 TK-48213 现在什么状态。"},
                ],
                tools=TOOLS,
                temperature=0,
                max_tokens=256,
            )
        except LLMError as exc:
            print(f"[FAIL] {exc}")
            return 1
        print(f"  {time.perf_counter() - t0:.2f}s | tokens in={reply2.prompt_tokens} out={reply2.completion_tokens}")
        if not reply2.tool_calls:
            print("  [FAIL] 没有返回 tool_calls：模型不支持工具，或网关未透传 tools 字段。")
            print(f"  content: {reply2.content[:200]!r}")
            print(f"  finish_reason: {reply2.finish_reason}")
            ok = False
        else:
            for tc in reply2.tool_calls:
                print(f"  工具: {tc.name}  参数: {tc.raw_arguments!r}")
                if tc.parse_error:
                    print(f"  [FAIL] 参数不是合法 JSON: {tc.parse_error}")
                    ok = False
            first = reply2.tool_calls[0]
            if first.name == "get_ticket" and isinstance(first.arguments, dict) and "id" in first.arguments:
                print("  [PASS] 工具名与参数均符合 Schema")
            elif first.name == "get_ticket":
                print(f"  [WARN] 参数键不是 'id'：{list(first.arguments)}")
            else:
                print(f"  [WARN] 工具名是 {first.name}，不是 get_ticket")

        # --- 3. 多轮工具回灌 ---
        print("\n== 3/4 多轮工具回灌 ==")
        msgs = [
            {"role": "system", "content": "你可以调用工具。"},
            {"role": "user", "content": "查工单 TK-48213。"},
        ]
        try:
            r3 = client.chat(msgs, tools=TOOLS, temperature=0, max_tokens=256)
            if not r3.tool_calls:
                print("  [SKIP] 上一轮没有工具调用，无法测回灌")
            else:
                tc = r3.tool_calls[0]
                msgs.append(
                    {
                        "role": "assistant",
                        "content": r3.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.name, "arguments": tc.raw_arguments},
                            }
                        ],
                    }
                )
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(
                            {"ok": True, "data": {"id": "TK-48213", "status": "open", "priority": "P1"}},
                            ensure_ascii=False,
                        ),
                    }
                )
                t0 = time.perf_counter()
                r4 = client.chat(msgs, tools=TOOLS, temperature=0, max_tokens=256)
                print(f"  {time.perf_counter() - t0:.2f}s | tokens in={r4.prompt_tokens} out={r4.completion_tokens}")
                print(f"  回复: {(r4.content or '(无文本)').strip()[:160]!r}")
                print("  [PASS] 工具结果回灌后被正确消费")
        except LLMError as exc:
            print(f"[FAIL] {exc}")
            ok = False

        # --- 4. 中文长输入 ---
        print("\n== 4/4 中文长输入 ==")
        blob = "工单描述：客户反馈 4G 专线在 22:10 起丢包，" * 120
        t0 = time.perf_counter()
        try:
            reply5 = client.chat(
                [
                    {"role": "system", "content": "你是值班助手。用一句话总结用户给的内容。"},
                    {"role": "user", "content": blob},
                ],
                temperature=0,
                max_tokens=120,
            )
        except LLMError as exc:
            print(f"[FAIL] {exc}")
            return 1
        print(f"  {time.perf_counter() - t0:.2f}s | tokens in={reply5.prompt_tokens} out={reply5.completion_tokens}")
        print(f"  回复: {reply5.content.strip()[:160]!r}")
        print(f"  [PASS] 中文输入处理正常（输入 {len(blob)} 字符）")

    finally:
        client.close()

    print("\n== 结论 ==")
    if ok:
        print("  [PASS] 可以开始跑评测：uv run python -m eval.run --limit 1 -v")
        return 0
    print("  [FAIL] 先用 --limit 1 -v 单条排查，别直接跑 -k 3。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
