FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.13.15
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN UV_COMPILE_BYTECODE=1 uv sync --locked --no-dev
COPY context_store context_store
ENV HOST=0.0.0.0 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 FEAST_USAGE=False
USER 1000
EXPOSE 8000
CMD [".venv/bin/python", "-m", "context_store", "serve"]
