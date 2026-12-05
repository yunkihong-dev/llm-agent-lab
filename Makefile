# 로컬 개발: API(8000) + 엔진
#   make up                 가짜 엔진(mock, :8001) — 속도/인프라 실험용, 답은 항상 같음
#   make up ENGINE=ollama   진짜 모델(Ollama, :11434) — gemma3:4b 등 실제 답변
RUN := .run
ENGINE ?= mock
ifeq ($(ENGINE),ollama)
  ENGINE_URL := http://127.0.0.1:11434
  UP_MODEL := gemma3:4b
else
  ENGINE_URL := http://127.0.0.1:8001
  UP_MODEL := mock-7b
endif
# ask/bench는 지금 켜져 있는 엔진의 모델을 자동으로 쓴다 (make up 때 기록). MODEL=... 로 덮어쓰기 가능
MODEL ?= $(or $(shell cat $(RUN)/model 2>/dev/null),$(UP_MODEL))

up: down   # 켜져 있던 게 있으면 끄고 새로 켠다
	@mkdir -p $(RUN)
ifeq ($(ENGINE),ollama)
	@curl -sf localhost:11434/api/version >/dev/null || (echo "Ollama가 꺼져 있어요. Ollama 앱을 켜거나 'ollama serve'를 먼저 실행하세요." && exit 1)
else
	@cd components/engine/mock && (uv run uvicorn server:app --port 8001 --log-level warning > ../../../$(RUN)/engine.log 2>&1 & echo $$! > ../../../$(RUN)/engine.pid)
endif
	@cd components/api && (ENGINE_URL=$(ENGINE_URL) uv run uvicorn app.main:app --port 8000 --log-level warning > ../../$(RUN)/api.log 2>&1 & echo $$! > ../../$(RUN)/api.pid)
	@curl -s --retry 30 --retry-connrefused --retry-delay 1 localhost:8000/health; echo
	@echo "$(UP_MODEL)" > $(RUN)/model
	@echo "engine=$(ENGINE)  model=$(UP_MODEL)"

down:
	@-pkill -f "uvicorn server:app --port 8001"; pkill -f "uvicorn app.main:app --port 8000"; rm -f $(RUN)/*.pid $(RUN)/model
	@for i in $$(seq 1 50); do lsof -iTCP:8000 -iTCP:8001 -sTCP:LISTEN >/dev/null || break; perl -e 'select(undef,undef,undef,0.1)'; done; echo stopped

# 질문 한 번:  make ask Q="하늘은 왜 파래?"   (ENGINE=ollama 이면 MODEL 기본값이 gemma3:4b)
ask:
	@curl -sN localhost:8000/v1/chat/completions -H "authorization: Bearer $(or $(KEY),sk-dev-team-a)" \
	  -H "content-type: application/json" \
	  -d '{"model":"$(MODEL)","stream":true,"max_tokens":$(or $(MAX),300),"messages":[{"role":"user","content":"$(or $(Q),안녕)"}]}' \
	  | python3 -u tools/ask.py

bench:
	@cd tools/bench && uv run python bench.py --model "$(MODEL)" -n $(or $(N),64) -c $(or $(C),16) --max-tokens $(or $(MAX),64) --api-key $(or $(KEY),sk-dev-bench)

token:   # 로컬 IdP 흉내: 서명키 생성(최초 1회) 후 JWT 발급.  make token T=team-a
	@test -f .run/devauth/jwks.json || uv run --project tools/devauth python tools/devauth/devauth.py keygen >/dev/null
	@uv run --project tools/devauth python tools/devauth/devauth.py mint --tenant $(or $(T),team-a)

test:
	@cd components/api && uv run pytest -q

.PHONY: up down ask bench token test
