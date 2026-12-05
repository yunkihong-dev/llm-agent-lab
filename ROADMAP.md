# LLM 서빙 플랫폼 — 로드맵

한 단계씩 만들고, 단계마다 **직접 돌려서 확인**한 뒤 다음으로 넘어간다.
GPU가 필요한 단계 전까지는 맥(로컬)에서 진행하고, 엔진은 같은 API를 흉내 내는
mock 엔진으로 대신한다. 나중에 vLLM/SGLang으로 바꿔도 위쪽(API·게이트웨이·벤치)은 그대로 둔다.

## 컴포넌트 분리 원칙

배포 때 "모델만 / 엔진만 / API만 / 게이트웨이 설정만" 바뀔 수 있으므로 의존을 섞지 않는다.

| 컴포넌트 | 폴더 | 무엇이 바뀌나 | 태그 예시 |
|---|---|---|---|
| model | `components/model` | HF repo + **revision sha** + 스토리지 경로 | `model/qwen2.5-7b@a1b2c3d` |
| engine | `components/engine` | vLLM/SGLang 이미지·버전·실행 인자 | `engine/v0.3.0` |
| api | `components/api` | FastAPI 코드(인증·인가·한도·토큰화·툴콜) | `api/v0.5.1` |
| gateway | `components/gateway` | 라우팅·TLS·레이트리밋 설정 | `gateway/v0.2.0` |
| obs | `components/obs` | 관측 스택 이미지·scrape 대상·대시보드 | `obs/v0.1.0` |
| **header** | `platform/` | 위 컴포넌트들의 버전을 묶은 릴리스 매니페스트 | `release/2026.12.05-1` |

## 단계

| # | 주제 | 상태 |
|---|---|---|
| 1 | HTTP · OpenAI 호환 API · 스트리밍(SSE) · **TTFT/TPOT/ITL/E2E 측정** | ✅ |
| 2 | 인증(API Key · JWT/JWKS) · 인가(테넌트별 모델) · 한도(RPM 토큰버킷 · 동시성 · 일일 토큰 예약/정산) | ✅ |
| 3 | 게이트웨이(Envoy) — TLS·리다이렉트·경로 화이트리스트·본문 제한·전체 요청률 제한·타임아웃·request-id·접근 로그 | ✅ |
| 4 | 컨테이너화 + k3s(k3d) — CPU/GPU 노드풀(label·taint), API 2대 + Redis 공유 한도, 무중단 롤링 업데이트 | ✅ |
| 5 | Observability — Prometheus 메트릭, Loki 로그, OpenTelemetry 트레이스(APM), Grafana | ✅ |
| 6 | 툴 콜링 · MCP 서버 연동 · **에이전트 루프**(모델이 툴을 여러 번 부르며 스스로 반복, 최대 스텝·타임아웃·스텝별 트레이스) · **RAG**(임베딩 + 벡터DB, retrieval 컴포넌트 분리) — 같은 질문을 그냥/RAG/툴콜/에이전트로 비교 | 진행 중 |
| 7 | 보안 — 민감정보 토큰화(PII, 툴 인자 포함), 시크릿 관리, NetworkPolicy, 감사 로그(툴 호출 포함) | |
| 8 | 네트워크·권한 — VPC 대신 namespace+NetworkPolicy, IAM 대신 ServiceAccount/RBAC·MinIO 버킷 정책, GPU 노드는 fake-gpu-operator로 `nvidia.com/gpu` 스케줄링·device plugin 흐름 재현 | |
| 9 | 실제 엔진 서빙 — vLLM CPU 백엔드 + 작은 모델(0.5B), HF → MinIO(S3 호환) 업로드 + revision sha 검증 | |
| 10 | 배포 파이프라인 — 태그 기반 CI → GitOps(Argo CD) YAML 생성 → header 릴리스 | |
| 11 | 스케일 아웃 — DP 복제 + prefix-aware 라우팅은 로컬에서 실측, TP/PP/EP·멀티노드(LWS/Ray)는 매니페스트·계산으로 | |

## 6단계 진행 상황 (2026-12-05, 다른 컴퓨터에서 이어서 하기 위한 메모)
된 것 (테스트: `components/api` 44개, `components/agent` 14개 통과):
- mock 엔진의 툴 콜 흉내(`mock_tool_steps`, `mock_parallel`), API의 `/v1/me` · 테넌트별 `tools` 정책 · 모델별 엔진 라우팅(`model_engines`)
- MCP 툴 서버 `components/tools/platform`(:8002) — calculator, current_time, latency, request_stats, engine_load(뒤 3개는 Prometheus 조회)
- 에이전트 서비스 `components/agent`(:8003) — `POST /v1/agent/runs`(SSE), 스텝·시간·툴 시간 상한, 중복 호출 차단, 툴 권한, 스텝별 트레이스·메트릭·로그
- 게이트웨이 `/v1/agent/` 라우트, `make up`에 포함, `make agent Q="..."`, `make agent-tools`

남은 것:
- 모델: llama3.1(Ollama)은 1스텝 툴 콜은 되지만 툴 결과를 받은 뒤에는 없는 툴 이름을 글로 써 버린다(다단계에 부적합). 더 나은 모델 필요
  → 계획: NVIDIA GPU가 달린 윈도우 PC에서 엔진을 돌리고 `api.yaml`의 `model_engines`에 주소를 추가. `kimi-k3:cloud`는 Ollama 클라우드 크레딧이 없어 미사용
- 에이전트: 글로 새어 나온 툴 콜(JSON 텍스트)을 툴 콜로 구제하는 방어 로직
- k8s: agent·tools 이미지 빌드/매니페스트(`deploy/k8s`), `make k8s-deploy`에 추가 (scrape-k8s.yaml에는 agent 대상만 먼저 들어가 있음)
- 웹 UI의 에이전트 탭, Grafana 대시보드의 에이전트 패널, `docs/06-*.md`, README
- RAG(임베딩 + 벡터DB, retrieval 컴포넌트) — 에이전트의 툴로 붙일 예정
- 참고: 맥(16GB)에서 Docker(k3d + 관측) + 로컬 모델을 같이 돌리면 스왑으로 전부 느려진다. 로컬 모델 실측 때는 `k3d cluster stop llm`

### 윈도우 PC(RTX 4070 SUPER 12GB)에서 이어서 한 것 (2026-12-05, 아직 커밋 전)
된 것 (테스트: `components/api` 44개, `components/agent` 23개 통과 — `uv run --python 3.12 pytest -q`):
- 글로 새어 나온 툴 콜 구제: `components/agent/app/rescue.py`, 이벤트 `message.retracted`, 메트릭 `llm_agent_rescued_tool_calls_total`
- 윈도우에서 돌리기: 설정 파일을 UTF-8로 읽기, `.gitattributes`(LF 고정), Docker·make 없이 띄우는 `tools/dev.py`(입구 :8088) — mock으로 에이전트 실행 확인
- k8s: `deploy/k8s/agent.yaml` · `tools.yaml`, obs Service에 9090, Makefile의 `k8s-images` · `k8s-deploy`에 추가 — **작성만 함, 배포는 아직 안 돌려 봄**
- 웹 UI 에이전트 탭, Grafana 에이전트 패널(id 17~24) — **작성만 함, 브라우저·Grafana에서 아직 확인 안 함**
- 엔진: Ollama 0.40.21 + `qwen2.5:7b` 설치, `api.yaml`에 `model_engines.gpu` 추가 — **실측은 아직**
- WSL(3.0.5) · Docker Desktop 설치 — **재부팅 후** `wsl --install -d Ubuntu`, Docker Desktop 첫 실행(약관 동의, WSL 통합 켜기)

재부팅 뒤 할 일:
1. WSL Ubuntu 안에 make · uv · k3d · kubectl 설치 → `make up` / `make obs-up` / `make k8s-up`으로 위의 "작성만 함" 항목 확인
2. `qwen2.5:7b`로 다단계 툴 콜 실측(llama3.1과 비교) → `docs/06-*.md`, README
3. RAG(임베딩 + 벡터DB, retrieval 컴포넌트)
4. 실제 엔진을 vLLM(WSL2 + Docker + GPU)로 올릴지 결정 — 지금은 Ollama

### 같은 날 이어서 — 모델 실측, 코딩 에이전트 (2026-12-05)
테스트: `components/api` 44 · `components/agent` 25 · `components/tools/code` 39 통과.

**모델 실측** (`python tools/agent_eval.py --models a,b --n 5`, 질문 9종 × 5회 = 45)
| 모델 | 통과 | 메모 |
|---|---|---|
| gemma4:12b (8.0GB) | **45** | 다단계(앞 툴의 결과 → 뒤 툴의 인자)까지 전부. 에이전트용으로 채택 |
| qwen2.5:7b | 34 | `current_time`을 안 부르고 2023년이라 단정 |
| qwen2.5:14b | 33 | 의존하는 툴을 값까지 지어내 한꺼번에 부름. `serial_tools`를 켜면 37 |
| qwen3.5:9b | 27 | 툴은 맞게 부르는데 최종 답이 빈 문자열(18번). thinking 출력 처리 문제로 추정, **원인 미확인** |
| llama3.1 | 26 | 툴이 필요 없는 질문에도 툴을 부름 |
- 앞의 셋은 max_tokens 400, gemma4·qwen3.5는 2000으로 쟀다(조건이 완전히 같지는 않다).
- 프롬프트 문구에 민감하다: "너는 오늘 날짜를 모른다" → qwen2.5:14b가 툴 대신 "모르니 알려 달라"로 끝냄 → "툴로만 알 수 있다, 되묻지 말라"로 고침.
- 런타임 옵션 `max_tool_calls_per_step`(요청은 `serial_tools`) 추가: 한 스텝에 툴 하나만 실행. 14b에는 이득, 7b에는 손해 → 기본은 끔.
- 윈도우에서 `current_time`이 시간대를 못 찾던 것: 툴 서버에 `tzdata` 추가.
- `kimi-k3:cloud`는 유료(Ollama 클라우드)라 쓰지 않는다. `api.yaml`에 이름만 남아 있다.

**코딩 에이전트** — 같은 에이전트 런타임에 프로필(`"profile": "coding"`)과 코딩용 MCP 툴 서버를 붙였다
- `components/tools/code`(:8004): list_files · search · read_file · edit_file · write_file · delete_path(휴지통 `.run/trash`로 이동) ·
  run_tests · run_command · start_process / process_output / stop_process(서버 실행) · http_request(localhost만)
- 터미널 명령은 `commands.allow`(시작 부분 일치)에 있으면 바로, 없으면 대화창에서 사람에게 묻는다(y 이번만 / a 항상 / n 거절).
  셸 기호(& | ; > <)와 경로로 지정한 프로그램은 항상 거절. 에이전트는 허용 목록과 승인 통로에 손댈 수 없다.
- 대화창: `coder`(= `python tools/dev.py code`). 플랫폼이 꺼져 있으면 띄우고 끝나면 끈다. 대화 기록은 작업 폴더별로 `.run/coder`에 남아 이어진다.
  작업 폴더는 기본이 이 패키지 **밖**의 `../coder-workspace`(산출물이 플랫폼 코드와 섞이지 않게). `--here`, `--dir`.
- 모델: `gemma4-12b-64k` = gemma4:12b에 컨텍스트만 64K (`ollama create`로 만든다: `FROM gemma4:12b` + `PARAMETER num_ctx 65536`). 12GB 중 약 11.3GB 사용.
- 테넌트 `coder`(키 `sk-dev-coder`), 툴 정책 `code__*`.

**아직 확인 못 한 것**
- 작업 폴더 분리 · delete_path · 서버 실행 · 승인 질문: 테스트는 통과했지만 **대화창으로 끝까지 돌려 본 적은 없다**(읽기·검색·run_command 거절·대화 이어가기까지만 실제로 확인).
- 대화창에 키보드로 직접 입력하는 것(한글, 실행 중 Ctrl+C)은 파이프 입력으로만 시험했다.
- 12B 모델의 코딩 품질은 낮다: 확인 없이 단정하고, 하지 않은 일을 했다고 보고한 적이 있다. 작은 단위로 시키고 결과를 직접 확인할 것.
- 웹 UI 에이전트 탭 · Grafana 에이전트 패널 · k8s(agent/tools) 배포는 여전히 **작성만 함**. WSL Ubuntu · Docker는 재부팅 뒤 설치 필요.
- 코딩용 툴 서버는 로컬 전용이다(내 PC의 파일을 고치고 명령을 실행한다). k8s·게이트웨이에는 넣지 않는다.
- `docs/06-*.md`, README, RAG는 아직.

## 순서 변경 (2026-12-05)
에이전트(툴 콜링)를 보안보다 먼저 한다. 5단계의 트레이스가 있어야 에이전트 루프의 LLM 호출·툴 호출이 어디서 시간을 쓰는지 보이고,
툴 콜이 생긴 뒤에 보안을 해야 막을 대상(툴 인자의 PII, 툴 호출 감사)이 구체적이기 때문이다.

## 로컬 전용 원칙 (2026-12-05 결정)
클라우드 없이 맥 한 대(arm64, Docker 8GB)에서 한다.
- 클라우드 리소스 → 로컬 대응물: S3 → **MinIO**, EKS/GKE → **k3d(k3s)** 멀티노드, VPC → **NetworkPolicy**, IAM → **RBAC + 버킷 정책**
- NVIDIA GPU는 없다 → `nvidia.com/gpu` 리소스는 **fake-gpu-operator**로 흉내, 실제 추론은 vLLM **CPU** 백엔드.
  매니페스트는 GPU 클러스터에서도 그대로 쓰이게(노드 셀렉터·리소스 값만 다르게) 짠다.
