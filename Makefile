# 로컬 개발용: mock 엔진(8001) + API(8000)
RUN := .run
up:
	@mkdir -p $(RUN)
	@cd components/engine/mock && (uv run uvicorn server:app --port 8001 --log-level warning > ../../../$(RUN)/engine.log 2>&1 & echo $$! > ../../../$(RUN)/engine.pid)
	@cd components/api && (uv run uvicorn app.main:app --port 8000 --log-level warning > ../../$(RUN)/api.log 2>&1 & echo $$! > ../../$(RUN)/api.pid)
	@curl -s --retry 30 --retry-connrefused --retry-delay 1 localhost:8000/health; echo
down:
	@-pkill -f "uvicorn server:app --port 8001"; pkill -f "uvicorn app.main:app --port 8000"; rm -rf $(RUN); echo stopped
bench:
	@cd tools/bench && uv run python bench.py -n $(or $(N),64) -c $(or $(C),16)
.PHONY: up down bench
