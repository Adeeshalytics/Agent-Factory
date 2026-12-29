# Built from the repository root, so the image gets the versions pinned in uv.lock.
FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.13.15
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY services/sanctions-list/sanctions_list.py .
USER 1000
EXPOSE 8000
CMD [".venv/bin/python", "sanctions_list.py"]
