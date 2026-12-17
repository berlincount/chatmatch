FROM ghcr.io/astral-sh/uv:0.13.16 AS uv
FROM python:3.15-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y binutils procps git && apt-get clean
RUN --mount=from=uv,source=/uv,target=./uv ./uv venv /opt/venv
ENV VIRTUAL_ENV=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv --mount=from=uv,source=/uv,target=./uv ./uv pip install -r requirements.txt
# Copy the app *and* its .git tree (not in .dockerignore) so the image can
# self-identify. This makes a plain `docker build .` produce a stamped image
# with no required build args.
COPY . .
# --- Build identifier -----------------------------------------------------
# Detect the commit id and whether the source has uncommitted tracked changes.
# `git diff-index --quiet HEAD` is the canonical dirtiness check: exit 0 =
# clean, 1 = dirty, and it ignores untracked files (so build artifacts, .venv,
# instance/, etc. never count). Explicit build args override the detection so
# `docker build --build-arg COMMIT_ID=... --build-arg COMMIT_DIRTY=...` still
# works and non-git contexts can be stamped manually.
ARG COMMIT_ID=""
ARG COMMIT_DIRTY=""
RUN set -e; \
    if [ -z "$COMMIT_ID" ]; then \
        COMMIT_ID=$(git log -1 --format=%h 2>/dev/null || echo unknown); \
    fi; \
    if [ -z "$COMMIT_DIRTY" ]; then \
        if git diff-index --quiet HEAD 2>/dev/null; then COMMIT_DIRTY=0; else COMMIT_DIRTY=1; fi; \
    fi; \
    printf 'export COMMIT_ID=%s\nexport COMMIT_DIRTY=%s\n' "$COMMIT_ID" "$COMMIT_DIRTY" > /build.env; \
    . /build.env; \
    echo "Build identifier: COMMIT_ID=${COMMIT_ID} COMMIT_DIRTY=${COMMIT_DIRTY}"
# Defaults so `docker inspect` shows the vars; the CMD below loads the real
# detected values from /build.env before starting the server.
ENV COMMIT_ID="" COMMIT_DIRTY=""
EXPOSE 8080
CMD ["/bin/sh", "-c", ". /build.env && exec gunicorn --log-file=- --capture-output --log-level=debug --error-log=- --access-logfile=- --bind=0.0.0.0:8080 'app:create_app()'"]
