# 로컬 개발: API(8000) + 엔진. mock 엔진(:8001)은 항상 켜지고, 모델 이름에 따라 API가 엔진을 고른다(api.yaml의 model_engines)
#   make up                 기본 모델 = mock-7b — 속도/인프라 실험용, 답은 항상 같음
#   make up ENGINE=ollama   기본 모델 = gemma3:4b (Ollama, :11434) — 실제 답변. 에이전트는 qwen2.5:7b
RUN := .run
ENGINE ?= mock
ifeq ($(ENGINE),ollama)
  UP_MODEL := gemma3:4b
else
  UP_MODEL := mock-7b
endif
GW_NAME := llm-gateway
CA := components/gateway/certs/ca.crt
# 기본은 게이트웨이(HTTPS :8443) 경유. DIRECT=1 이면 API(:8000)에 직접, K8S=1 이면 k3s 클러스터(:9443)
ifeq ($(K8S),1)
  URL := https://localhost:9443
  TLS := --cacert $(CA)
else ifeq ($(DIRECT),1)
  URL := http://localhost:8000
  TLS :=
else
  URL := https://localhost:8443
  TLS := --cacert $(CA)
endif
include components/gateway/version.env
include components/obs/version.env
OBS_NAME := llm-obs
NET := llm-net
# 관측 스택(make obs-up)이 켜져 있을 때만 API·엔진이 트레이스/로그를 내보낸다 (필요할 때만 평가되는 변수)
OTEL_ENV = $(shell docker ps -q -f name=^$(OBS_NAME)$$ 2>/dev/null | grep -q . && echo OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318)

# ask/bench는 지금 켜져 있는 엔진의 모델을 자동으로 쓴다 (make up 때 기록). MODEL=... 로 덮어쓰기 가능
ifeq ($(K8S),1)
MODEL ?= $(or $(shell cat $(RUN)/k8s-model 2>/dev/null),mock-7b)
else
MODEL ?= $(or $(shell cat $(RUN)/model 2>/dev/null),$(UP_MODEL))
endif

up: down   # 켜져 있던 게 있으면 끄고 새로 켠다
	@mkdir -p $(RUN)
ifeq ($(ENGINE),ollama)
	@curl -sf localhost:11434/api/version >/dev/null || (echo "Ollama가 꺼져 있어요. Ollama 앱을 켜거나 'ollama serve'를 먼저 실행하세요." && exit 1)
endif
	@cd components/engine/mock && (env $(OTEL_ENV) uv run uvicorn server:app --port 8001 --log-level warning > ../../../$(RUN)/engine.log 2>&1 & echo $$! > ../../../$(RUN)/engine.pid)
	@cd components/tools/platform && (PROM_URL=http://127.0.0.1:9090 uv run uvicorn server:app --port 8002 --log-level warning > ../../../$(RUN)/tools.log 2>&1 & echo $$! > ../../../$(RUN)/tools.pid)
	@(python3 -m http.server 8090 --bind 0.0.0.0 --directory components/ui > $(RUN)/ui.log 2>&1 & echo $$! > $(RUN)/ui.pid)
	@cd components/api && (env $(OTEL_ENV) API_VERSION=$(API_V) uv run uvicorn app.main:app --port 8000 --log-level warning > ../../$(RUN)/api.log 2>&1 & echo $$! > ../../$(RUN)/api.pid)
	@curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null localhost:8000/health
	@cd components/agent && (env $(OTEL_ENV) AGENT_VERSION=$(AGENT_V) uv run uvicorn app.main:app --port 8003 --log-level warning > ../../$(RUN)/agent.log 2>&1 & echo $$! > ../../$(RUN)/agent.pid)
	@curl -s --retry 30 --retry-connrefused --retry-delay 1 -o /dev/null localhost:8003/readyz
	@components/gateway/mkcert.sh >/dev/null
	@docker network inspect $(NET) >/dev/null 2>&1 || docker network create $(NET) >/dev/null
	@docker run -d --name $(GW_NAME) --network $(NET) --network-alias gateway --add-host api:host-gateway --add-host agent:host-gateway --add-host ui:host-gateway -p 8443:8443 -p 8080:8080 -p 127.0.0.1:9901:9901 \
	  -v $(CURDIR)/components/gateway/envoy/envoy.yaml:/etc/envoy/envoy.yaml:ro \
	  -v $(CURDIR)/components/gateway/certs:/certs:ro $(ENVOY_IMAGE) >/dev/null
	@curl -s --retry 30 --retry-all-errors --retry-delay 1 --cacert $(CA) https://localhost:8443/health; echo
	@echo "$(UP_MODEL)" > $(RUN)/model
	@echo "engine=$(ENGINE)  model=$(UP_MODEL)  obs=$(if $(OTEL_ENV),on (Grafana http://localhost:3000),off (make obs-up 후 make up))"
	@echo "UI: https://localhost:8443/"

down:
	@-docker rm -f $(GW_NAME) >/dev/null 2>&1
	@-pkill -f "uvicorn server:app --port 8001"; pkill -f "uvicorn app.main:app --port 8000"; pkill -f "uvicorn app.main:app --port 8003"; pkill -f "uvicorn server:app --port 8002"; pkill -f "http.server 8090"; rm -f $(RUN)/*.pid $(RUN)/model
	@for i in $$(seq 1 50); do lsof -iTCP:8000 -iTCP:8001 -iTCP:8002 -iTCP:8003 -iTCP:8090 -sTCP:LISTEN >/dev/null || break; perl -e 'select(undef,undef,undef,0.1)'; done; echo stopped

# ===================== 5단계: 관측 스택 (Grafana · Prometheus · Loki · Tempo · OTel Collector) =====================
#   make obs-up     한 번 켜 두면 make up/down과 무관하게 계속 돈다. 켠 뒤 make up을 다시 해야 API가 내보내기 시작
#   make obs-down   끄기 (데이터도 사라진다)
#   make obs        Grafana 대시보드 열기        make trace ID=<x-trace-id>   해당 트레이스 열기
obs-up:
	@docker network inspect $(NET) >/dev/null 2>&1 || docker network create $(NET) >/dev/null
	@-docker rm -f $(OBS_NAME) >/dev/null 2>&1
	@docker run -d --name $(OBS_NAME) --network $(NET) --network-alias obs \
	  -p 3000:3000 -p 4317:4317 -p 4318:4318 -p 127.0.0.1:9090:9090 \
	  -e OTELCOL_EXTRA_ARGS=--config=file:/etc/llm/scrape.yaml \
	  -v $(CURDIR)/components/obs/otelcol/scrape-local.yaml:/etc/llm/scrape.yaml:ro \
	  -v $(CURDIR)/components/obs/grafana/dashboards.yaml:/otel-lgtm/grafana/conf/provisioning/dashboards/llm.yaml:ro \
	  -v $(CURDIR)/components/obs/grafana/dashboards:/etc/llm/dashboards:ro $(OBS_IMAGE) >/dev/null
	@printf "관측 스택 시작 중"; for i in $$(seq 1 90); do docker exec $(OBS_NAME) test -f /tmp/ready 2>/dev/null && break; printf .; sleep 1; done; echo
	@docker exec $(OBS_NAME) test -f /tmp/ready && echo "Grafana: http://localhost:3000/d/llm-serving  (API가 켜져 있었다면 make up 으로 다시 켜세요)"

obs-down:
	@-docker rm -f $(OBS_NAME) >/dev/null 2>&1; echo stopped

GRAFANA := $(if $(filter 1,$(K8S)),http://localhost:3001,http://localhost:3000)
obs:
	@open "$(GRAFANA)/d/llm-serving"

trace:   # make trace ID=<응답 헤더 x-trace-id>
	@open '$(GRAFANA)/explore?schemaVersion=1&panes={"a":{"datasource":"tempo","queries":[{"refId":"A","queryType":"traceql","query":"$(ID)"}]}}'

# 질문 한 번:  make ask Q="하늘은 왜 파래?"   (ENGINE=ollama 이면 MODEL 기본값이 gemma3:4b)
ask:
	@curl -sN $(TLS) $(URL)/v1/chat/completions -H "authorization: Bearer $(or $(KEY),sk-dev-team-a)" \
	  -H "content-type: application/json" \
	  -d '{"model":"$(MODEL)","stream":true,"max_tokens":$(or $(MAX),300),"messages":[{"role":"user","content":"$(or $(Q),안녕)"}]}' \
	  | python3 -u tools/ask.py

# ===================== 6단계: 에이전트 =====================
#   make agent Q="1234 곱하기 5678은?"        툴을 쓰는 실행. 스텝·툴 호출·답이 일어나는 대로 출력된다
#   make agent Q="..." STEPS=3 TOOLS=platform__calculator   스텝 상한·툴 제한
#   make up ENGINE=ollama 이면 모델은 qwen2.5:7b(다단계 툴 콜이 된다. llama3.1은 1스텝만 — docs/06). mock이면 각본대로 툴을 1번 부르고 답한다
#   make agent AGENT_MODEL=llama3.1:latest Q="..."   다른 모델로
AGENT_MODEL ?= $(if $(filter mock-7b,$(MODEL)),mock-7b,qwen2.5:7b)
agent:
	@Q='$(or $(Q),지금 몇 시야?)' python3 -c 'import json,os; print(json.dumps({"model":"$(AGENT_MODEL)","stream":True,"input":os.environ["Q"],"max_tokens":$(or $(MAX),$(if $(filter mock-7b,$(AGENT_MODEL)),40,400))} | ({"max_steps":int("$(STEPS)")} if "$(STEPS)" else {}) | ({"tools":"$(TOOLS)".split(",")} if "$(TOOLS)" else {}) | ({"params":json.loads(os.environ.get("PARAMS") or "{}")})))' \
	  | curl -sN $(TLS) $(URL)/v1/agent/runs -H "authorization: Bearer $(or $(KEY),sk-dev-team-a)" -H "content-type: application/json" -d @- \
	  | python3 -u tools/agent_cli.py

agent-tools:   # 이 키로 쓸 수 있는 툴 목록
	@curl -s $(TLS) $(URL)/v1/agent/tools -H "authorization: Bearer $(or $(KEY),sk-dev-team-a)" | python3 -c 'import json,sys; [print(t["name"].ljust(28), t["description"].split("\n")[0]) for t in json.load(sys.stdin)["data"]]'

bench:
	@cd tools/bench && uv run python bench.py --url $(URL) $(if $(TLS),--cacert ../../$(CA)) --model "$(MODEL)" -n $(or $(N),64) -c $(or $(C),16) --max-tokens $(or $(MAX),64) --api-key $(or $(KEY),sk-dev-bench)

token:   # 로컬 IdP 흉내: 서명키 생성(최초 1회) 후 JWT 발급.  make token T=team-a
	@test -f .run/devauth/jwks.json || uv run --project tools/devauth python tools/devauth/devauth.py keygen >/dev/null
	@uv run --project tools/devauth python tools/devauth/devauth.py mint --tenant $(or $(T),team-a)

gw-logs:   # 게이트웨이 접근 로그(JSON) 마지막 20줄
	@docker logs $(GW_NAME) 2>/dev/null | grep '^{' | tail -$(or $(N),20)

gw-stats:  # Envoy 내부 통계 중 핵심만
	@curl -s localhost:9901/stats | grep -E "gw_rl|cluster.api.(upstream_rq_(2xx|4xx|5xx|retry)|health_check.(healthy|failure)|membership_healthy)|ingress.downstream_rq_(2xx|4xx|5xx)" 

test:
	@cd components/api && uv run pytest -q

# ===================== 4단계: k3s(k3d) 클러스터 =====================
#   make k8s-up                 클러스터 생성 + 이미지 빌드/적재 + 배포 (처음 2~3분)
#   make ask K8S=1 Q="..."      클러스터 게이트웨이(:9443)로 질문
#   make k8s-engine ENGINE=ollama   ask/bench의 기본 모델을 gemma3:4b(맥의 Ollama)로 (되돌리기: ENGINE=mock)
#   make k8s-status / k8s-down
CLUSTER := llm
K := kubectl --context k3d-$(CLUSTER) -n llm
API_V := $(shell grep '^version' components/api/pyproject.toml | cut -d'"' -f2)
ENG_V := $(shell grep '^version' components/engine/mock/pyproject.toml | cut -d'"' -f2)
AGENT_V := $(shell grep '^version' components/agent/pyproject.toml | cut -d'"' -f2)
TOOLS_V := $(shell grep '^version' components/tools/platform/pyproject.toml | cut -d'"' -f2)

k8s-up: k8s-cluster k8s-images k8s-deploy

k8s-cluster:
	@k3d cluster get $(CLUSTER) >/dev/null 2>&1 || k3d cluster create $(CLUSTER) --agents 2 \
	  --k3s-arg "--disable=traefik@server:0" \
	  --k3s-arg "--node-label=pool=cpu@agent:0" \
	  --k3s-arg "--node-label=pool=gpu@agent:1" \
	  --k3s-arg "--node-taint=nvidia.com/gpu=present:NoSchedule@agent:1" \
	  -p "9443:9443@loadbalancer" -p "9080:9080@loadbalancer" -p "3001:3000@loadbalancer" --wait
	@docker port k3d-$(CLUSTER)-serverlb | grep -q '^3000/tcp' || k3d cluster edit $(CLUSTER) --port-add "3001:3000@loadbalancer" >/dev/null 2>&1   # 4단계에 만든 클러스터에 Grafana 포트 추가
	@kubectl --context k3d-$(CLUSTER) get nodes -L pool --no-headers

k8s-images:
	@docker build -q -t llm-api:$(API_V) components/api >/dev/null
	@docker build -q -t mock-engine:$(ENG_V) components/engine/mock >/dev/null
	@docker build -q -t llm-agent:$(AGENT_V) components/agent >/dev/null
	@docker build -q -t platform-tools:$(TOOLS_V) components/tools/platform >/dev/null
	@k3d image import -c $(CLUSTER) llm-api:$(API_V) mock-engine:$(ENG_V) llm-agent:$(AGENT_V) platform-tools:$(TOOLS_V) 2>&1 | tail -1

k8s-deploy:
	@components/gateway/mkcert.sh >/dev/null
	@kubectl --context k3d-$(CLUSTER) apply -f deploy/k8s/00-namespace.yaml >/dev/null
	@$(K) create configmap api-config --from-file=api.yaml=components/api/config/api.yaml --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@sed 's/port_redirect: 8443/port_redirect: 9443/' components/gateway/envoy/envoy.yaml > $(RUN)/envoy-k8s.yaml
	@$(K) create configmap envoy-config --from-file=envoy.yaml=$(RUN)/envoy-k8s.yaml --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@$(K) create configmap ui-files --from-file=index.html=components/ui/index.html --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@$(K) create secret tls gateway-tls --cert=components/gateway/certs/server.crt --key=components/gateway/certs/server.key --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@$(K) create configmap obs-scrape --from-file=scrape.yaml=components/obs/otelcol/scrape-k8s.yaml --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@$(K) create configmap obs-provider --from-file=components/obs/grafana/dashboards.yaml --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@$(K) create configmap obs-dashboards --from-file=components/obs/grafana/dashboards --dry-run=client -o yaml | kubectl --context k3d-$(CLUSTER) apply -f - >/dev/null
	@for f in obs redis engine api tools agent ui gateway; do \
	  h=$$(cat components/api/config/api.yaml $(RUN)/envoy-k8s.yaml components/ui/index.html | shasum | cut -c1-12); \
	  oh=$$(cat components/obs/otelcol/scrape-k8s.yaml components/obs/grafana/dashboards.yaml components/obs/grafana/dashboards/* | shasum | cut -c1-12); \
	  sed -e "s|CONFIG_HASH|$$h|" -e "s|OBS_HASH|$$oh|" -e "s|ENVOY_IMAGE|$(ENVOY_IMAGE)|" -e "s|OBS_IMAGE|$(OBS_IMAGE)|" -e "s|llm-api:[0-9.]*|llm-api:$(API_V)|" -e 's|API_VERSION, value: "[0-9.]*"|API_VERSION, value: "$(API_V)"|' -e "s|mock-engine:[0-9.]*|mock-engine:$(ENG_V)|" \
	      -e "s|llm-agent:[0-9.]*|llm-agent:$(AGENT_V)|" -e 's|AGENT_VERSION, value: "[0-9.]*"|AGENT_VERSION, value: "$(AGENT_V)"|' -e "s|platform-tools:[0-9.]*|platform-tools:$(TOOLS_V)|" deploy/k8s/$$f.yaml \
	  | kubectl --context k3d-$(CLUSTER) apply -f - | sed 's/^/  /'; done
	@for d in obs redis engine api tools agent ui gateway; do $(K) rollout status deploy/$$d --timeout=420s | tail -1; done   # obs는 첫 실행 때 이미지(약 900MB)를 받느라 몇 분 걸린다
	@echo mock-7b > $(RUN)/k8s-model
	@curl -s --retry 30 --retry-all-errors --retry-delay 1 --cacert $(CA) https://localhost:9443/health; echo
	@echo "UI: https://localhost:9443/   Grafana: http://localhost:3001/d/llm-serving"

k8s-engine:
	@echo $(UP_MODEL) > $(RUN)/k8s-model; echo "기본 모델: $(UP_MODEL)  (엔진은 모델 이름에 따라 API가 고른다)"

# 브라우저가 로컬 CA를 믿게 하기 (맥 로그인 키체인에 추가, 암호 창이 뜸). 안 하면 "안전하지 않음" 경고를 넘겨야 함
trust-ca:
	@components/gateway/mkcert.sh >/dev/null
	@security add-trusted-cert -r trustRoot -k $$HOME/Library/Keychains/login.keychain-db $(CA) && echo "CA trusted. 브라우저를 새로고침하세요."

ui:
	@open "$(if $(filter 1,$(K8S)),https://localhost:9443/,https://localhost:8443/)"

k8s-status:
	@kubectl --context k3d-$(CLUSTER) get nodes -L pool
	@echo; $(K) get pods -o wide

k8s-down:
	@k3d cluster delete $(CLUSTER)

.PHONY: agent agent-tools obs-up obs-down obs trace trust-ca ui up down ask bench token test gw-logs gw-stats k8s-up k8s-cluster k8s-images k8s-deploy k8s-engine k8s-status k8s-down
