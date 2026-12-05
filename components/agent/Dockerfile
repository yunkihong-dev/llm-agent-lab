# ---- build ----
FROM python:3.12-slim-bookworm AS build
RUN pip install --no-cache-dir uv==0.12.0
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app

# ---- run ----
FROM python:3.12-slim-bookworm
RUN useradd -u 10001 -M app
WORKDIR /app
COPY --from=build /app /app
COPY config /app/config
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8003
# 실행 중인 에이전트 run(최대 120초)이 끝날 때까지 기다렸다가 내려간다
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8003", "--timeout-graceful-shutdown", "150", "--log-level", "warning"]
