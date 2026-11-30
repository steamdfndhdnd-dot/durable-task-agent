# DutyPilot — 开发与演示入口
#
# Windows 上没装 make 也没关系：每个目标下面都写了对等的原生命令。
# 目标名固定为 up / seed / demo / eval / test，README 与 docs 都按这套引用。

.DEFAULT_GOAL := help
SHELL := /bin/sh

UV ?= uv
PY ?= $(UV) run python

.PHONY: help doctor up worker seed demo eval eval-k3 ablate bench bench1 test test-fast validate clean

help: ## 列出所有目标
	@grep -E '^[a-zA-Z_.-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

doctor: ## 环境自检：Python 版本、依赖、mcp 大版本
	@$(PY) -c "import sys, mcp, pydantic; print('python', sys.version.split()[0]); print('mcp   ', mcp.__version__ if hasattr(mcp,'__version__') else 'ok'); print('pydantic', pydantic.VERSION)"

up: ## 起 Temporal dev server（UI: http://127.0.0.1:8233）
	temporal server start-dev

worker: ## 起 Temporal worker（另开一个终端）
	$(PY) -m durable.worker

seed: ## 装载种子数据（默认 long_fifteen = 全量 15 张单；DATASET=xxx 换数据集）
	@$(PY) -m servers.seed --dataset $(or $(DATASET),long_fifteen)

demo: ## 演示一条带审批的完整任务（需 LLM_API_KEY）
	$(PY) -m durable.start T-017

eval: ## 跑基线 30 条（pass^1）
	$(PY) -m eval.run

eval-k3: ## 跑基线 30 条 × 3 次（出 pass^3）
	$(PY) -m eval.run -k 3

ablate: ## 消融表（4 行）
	$(PY) -m eval.ablate -k 3

bench: ## 跑 pass^3 并把数字自动写进 results/benchmark.md（需 LLM_API_KEY）
	$(PY) -m eval.run -k 3
	$(PY) -m scripts.update_benchmark --latest

bench1: ## 快速版：pass^1 + 写入（省钱，先看管道在真模型下通不通）
	$(PY) -m eval.run -k 1
	$(PY) -m scripts.update_benchmark --latest

test: ## 全量测试（含需要 Temporal 的慢用例）
	$(UV) run pytest -q

test-fast: ## 跳过 slow 用例
	$(UV) run pytest -q -m "not slow"

validate: ## 任务集静态校验
	$(PY) -m eval.validate

clean: ## 清掉运行期数据与评测产物
	@rm -f data/dutypilot.db data/dutypilot.db-wal data/dutypilot.db-shm
	@rm -rf eval/runs results/ablation-*
	@echo "cleaned"