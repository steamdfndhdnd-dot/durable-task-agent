"""持久化层：Temporal Workflow + Activity。

分层的意义：
- `workflows.py` 只有编排，没有 IO，也不 import 数据库/HTTP —— 可被 Temporal 重放而不产生副作用；
- `activities.py` 装所有真实 IO（起 MCP 子进程、调模型、读库、写报告），可失败、可重试；
- 重试的幂等靠 `trace_id = workflow_id`：同一条任务的每次重试都拿到同一个 trace_id，
  工具层据此生成相同的 idempotency_key，于是"跑了一半崩掉的任务"重试时只会重放已完成的动作，
  不会重复改状态、重复发通知、重复建变更单。

这就是项目名里 durable 的含义：崩了接着跑，work 不丢、副作用不多。
"""