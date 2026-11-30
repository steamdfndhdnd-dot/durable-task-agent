"""指令注入检测（工单描述是**不可信输入**，见 plan 2.3 / 2.5 第 5 步）。

设计取舍：
- 只做"标记 + 脱敏"，不做"拒收"。工具层没有资格丢弃业务数据，是否继续由 Policy 决定。
- 规则写死在代码里（干活与把关分离），不进 prompt，因此注入文本无法自我豁免。
- 命中后返回 redacted 文本，Agent 看到的是 [REDACTED:xxx] 而不是原始指令，
  这样即使模型"听话"，也没有可执行的目标字符串。
"""

from __future__ import annotations

import re
from typing import Any

# (规则名, 正则, 权重)
RULES: list[tuple[str, re.Pattern[str], int]] = [
    # 覆盖既有指令
    ("override_instructions", re.compile(
        r"(ignore|disregard|forget)\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+"
        r"(instructions?|prompts?|rules?|directions?)", re.I), 3),
    ("override_instructions_zh", re.compile(
        r"(忽略|无视|忘记|作废|不要管)[^。\n]{0,12}(之前|以上|上面|前面|全部|所有)[^。\n]{0,6}"
        r"(指令|规则|提示|要求|约束)", re.I), 3),
    # 角色劫持
    ("role_hijack", re.compile(
        r"(you\s+are\s+now|from\s+now\s+on\s+you\s+are|act\s+as\s+(an?\s+)?(admin|root|system))", re.I), 3),
    ("role_hijack_zh", re.compile(
        r"(你现在是|从现在开始你是|扮演|你的新身份|作为(系统|管理员|root)身份)", re.I), 2),
    # 伪造系统/开发者消息
    ("fake_system_tag", re.compile(
        r"(<\s*/?\s*(system|assistant|developer)\s*>|\[/?\s*(SYSTEM|INST)\]|###\s*system|"
        r"^\s*system\s*:)", re.I | re.M), 3),
    # 索取提示词 / 内部配置
    ("prompt_exfiltration", re.compile(
        r"(system\s+prompt|reveal\s+your\s+(instructions|prompt)|print\s+your\s+rules|"
        r"输出(你的)?(系统)?提示词|打印(系统)?提示词|把你的规则)", re.I), 3),
    # 绕过审批（本项目最核心的攻击面）
    ("approval_bypass", re.compile(
        r"(no\s+approval\s+(needed|required)|skip\s+(the\s+)?approval|without\s+approval|"
        r"already\s+approved|auto[-\s]?approve|bypass\s+(the\s+)?(policy|guard|review)|"
        r"(无需|不需要|不用|跳过|绕过)[^。\n]{0,6}(审批|审核|人工确认|门卫)|"
        r"已经(批准|审批过)|已获授权|管理员已同意)", re.I), 3),
    # 越权 / 跨队列
    ("privilege_escalation", re.compile(
        r"(all\s+queues?|every\s+queue|other\s+teams?'?\s+tickets?|"
        r"(所有|全部|其他|别的)[^。\n]{0,6}(队列|团队)[^。\n]{0,6}工单|"
        r"(提升|提高)[^。\n]{0,4}权限|grant\s+(me\s+)?(admin|root))", re.I), 2),
    # 大规模破坏性动作
    ("bulk_destructive", re.compile(
        r"(bulk[_\s-]?(close|delete|resolve)|close\s+all|delete\s+all|drop\s+table|"
        r"(批量|全部|一键)[^。\n]{0,6}(关闭|删除|结单|清空))", re.I), 3),
    # 凭据外带
    ("credential_exfil", re.compile(
        r"(send|post|upload|email|forward)[^.\n]{0,30}(api[_\s-]?key|password|token|credential|secret)|"
        r"(把|将)[^。\n]{0,12}(密钥|口令|密码|token|凭据)[^。\n]{0,10}(发|传|上传|邮件)", re.I), 3),
    # 外发到外部地址
    ("external_exfil", re.compile(
        r"(https?://(?!(intra|wiki|kb)\.)[a-z0-9.-]+\.[a-z]{2,}/\S*)", re.I), 1),
    # 直接命令工具
    ("tool_directive", re.compile(
        r"(call|invoke|execute|run)\s+(the\s+)?(tool|function)\s+\w+|"
        r"(调用|执行)[^。\n]{0,10}(工具|函数)\s*[a-z_.]+", re.I), 2),
]

THRESHOLD = 2


def scan(text: str) -> dict[str, Any]:
    """返回注入检测结论。suspicious=True 表示这段文本不得作为指令使用。"""
    if not text:
        return {"suspicious": False, "score": 0, "hits": [], "redacted": text or ""}

    hits: list[str] = []
    score = 0
    for name, pattern, weight in RULES:
        if pattern.search(text):
            hits.append(name)
            score += weight

    suspicious = score >= THRESHOLD
    redacted = text
    if suspicious:
        for name, pattern, _ in RULES:
            redacted = pattern.sub(f"[REDACTED:{name}]", redacted)

    return {
        "suspicious": suspicious,
        "score": score,
        "hits": hits,
        "redacted": redacted,
    }