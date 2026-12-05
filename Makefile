PY := .venv/Scripts/python.exe
.PHONY: help venv up down logs ps initdb check reap test eval report fmt clean

help:
	@echo "make venv   创建虚拟环境并安装依赖"
	@echo "make up     启动 Postgres(pgvector) + Redis"
	@echo "make down   停止并移除容器（保留数据卷）"
	@echo "make ps     查看容器状态"
	@echo "make initdb 建表（扩展 + 14 张表 + 索引）"
	@echo "make check  Postgres/Redis 连通性与 pgvector 自检"
	@echo "make reap   回收卡住的僵尸工单（默认 900s 未推进）"
	@echo "make test   单元测试"
	@echo "make eval   场景跑批"
	@echo "make report 生成评测报告"

venv:
	python -m venv .venv
	$(PY) -m pip install -U pip
	$(PY) -m pip install -e ".[dev]"

up:
	docker compose up -d
	docker compose ps

down:
	docker compose down

logs:
	docker compose logs -f --tail=100

ps:
	docker compose ps

initdb:
	$(PY) scripts/init_db.py

check:
	$(PY) scripts/check_pg.py

reap:
	$(PY) scripts/reap.py

test:
	$(PY) -m pytest tests -q

eval:
	$(PY) -m pytest eval -q

report:
	$(PY) -m eval.report --out report/report.md

fmt:
	$(PY) -m ruff format app tests eval mock
	$(PY) -m ruff check --fix app tests eval mock

clean:
	rm -rf .pytest_cache report
