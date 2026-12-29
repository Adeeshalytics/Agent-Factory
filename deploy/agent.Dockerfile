# One release of one agent. forge apply puts exactly these files in the build folder.
FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.13.15
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Compiled now, not at every start: the agent is closed while a new release starts.
RUN UV_COMPILE_BYTECODE=1 uv sync --locked --no-dev --no-install-project
COPY . .
ARG PACKAGE
ENV PACKAGE=$PACKAGE HOST=0.0.0.0 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Its own traces would hold whole cases.
ENV OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false
USER 1000
EXPOSE 8000
# exec, so that the service gets the stop signal and finishes its requests.
CMD ["sh", "-c", "exec .venv/bin/python -m runtime.service $PACKAGE"]
