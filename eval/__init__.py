"""评测层：任务定义、判定器、主跑器、模拟审批人、脚本化假模型。

评测只认可观测事实（DB / 文件 / 审批记录），不认 Agent 的自述。
"""

__all__ = ["grader", "run", "mock_approver", "scripted"]