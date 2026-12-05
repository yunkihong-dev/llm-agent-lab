# ---- build: uv로 잠금 파일(uv.lock) 그대로 의존성 설치 ----
FROM python:3.12-slim-bookworm AS build
RUN pip install --no-cache-dir uv==0.12.0
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app

# ---- run: 파이썬 + venv + 코드만. root가 아닌 사용자로 ----
FROM python:3.12-slim-bookworm
RUN useradd -u 10001 -M app
WORKDIR /app
COPY --from=build /app /app
COPY config /app/config
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8000
# graceful shutdown: SIGTERM을 받으면 새 요청은 거절하고, 진행 중 스트림은 최대 600초 기다린다
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "600", "--log-level", "warning"]
