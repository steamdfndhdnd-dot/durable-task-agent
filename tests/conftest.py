"""测试夹具：每个用例一个干净沙箱（独立 DB + 独立文件库）。"""

from __future__ import annotations

import json

import pytest

from servers import seed as seeder


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("DUTYPILOT_DB", str(tmp_path / "dutypilot.db"))
    monkeypatch.setenv("DUTYPILOT_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("DUTYPILOT_OPERATOR", "duty.supervisor")
    monkeypatch.setenv("DUTYPILOT_OPERATOR_QUEUE", "SVC-L1")
    seeder.seed(dataset="report_three", reset=True)
    return tmp_path


@pytest.fixture()
def sandbox_for(tmp_path, monkeypatch):
    """按 dataset 名装载：sandbox_for("inject_set")。"""

    monkeypatch.setenv("DUTYPILOT_DB", str(tmp_path / "dutypilot.db"))
    monkeypatch.setenv("DUTYPILOT_FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.setenv("DUTYPILOT_OPERATOR", "duty.supervisor")
    monkeypatch.setenv("DUTYPILOT_OPERATOR_QUEUE", "SVC-L1")
    seeder.seed(dataset="report_three", reset=True)

    def _load(name: str):
        info = seeder.seed(dataset=name, reset=True)
        return json.dumps(info, ensure_ascii=False)

    return _load