FROM ghcr.io/astral-sh/uv:0.13.16 AS uv
FROM python:3.15-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y binutils procps && apt-get clean
RUN --mount=from=uv,source=/uv,target=./uv ./uv venv /opt/venv
ENV VIRTUAL_ENV=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv --mount=from=uv,source=/uv,target=./uv ./uv pip install -r requirements.txt
COPY . .
EXPOSE 8080
CMD ["gunicorn", "--log-file=-", "--capture-output", "--log-level=debug", "--error-log=-", "--access-logfile=-", "--bind=0.0.0.0:8080", "app:create_app()"]
