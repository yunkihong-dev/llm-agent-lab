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
	@cd tools/bench && uv run python bench.py -n $(or $(N),64) -c $(or $(C),16) --api-key $(or $(KEY),sk-dev-bench)
.PHONY: up down bench
token:   # 로컬 IdP 흉내: 서명키 생성(최초 1회) 후 JWT 발급.  make token T=team-a
	@test -f .run/devauth/jwks.json || uv run --project tools/devauth python tools/devauth/devauth.py keygen >/dev/null
	@uv run --project tools/devauth python tools/devauth/devauth.py mint --tenant $(or $(T),team-a)
test:
	@cd components/api && uv run pytest -q
.PHONY: token test
