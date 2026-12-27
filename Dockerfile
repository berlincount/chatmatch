FROM ghcr.io/astral-sh/uv:0.13.16 AS uv
FROM python:3.15-slim-bookworm
# All meeting times are computed as naive local datetimes (datetime.now()), so
# the process timezone must be Europe/Berlin or every displayed/emailed time —
# and the "slot already passed" cutoff — would be shifted off Berlin wall-clock.
ENV TZ=Europe/Berlin
WORKDIR /app
RUN apt-get update && apt-get install -y binutils procps git && apt-get clean
RUN --mount=from=uv,source=/uv,target=./uv ./uv venv /opt/venv
ENV VIRTUAL_ENV=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv --mount=from=uv,source=/uv,target=./uv ./uv pip install -r requirements.txt
# Run as an unprivileged user. The app writes to instance/ (SQLite) and the
# session cache dir at runtime, so both must be owned by it. /build.env is
# pre-created here (as root) and handed to that user: the build-identifier
# step below runs after USER chatmatch, and a non-root process cannot create
# files in / — writing there directly failed with "permission denied".
RUN useradd --create-home --shell /usr/sbin/nologin chatmatch \
    && mkdir -p /app/instance /app/sessions \
    && chown -R chatmatch:chatmatch /app \
    && touch /build.env \
    && chown chatmatch:chatmatch /build.env
USER chatmatch
# Copy the app *and* its .git tree (not in .dockerignore) so the image can
# self-identify. This makes a plain `docker build .` produce a stamped image
# with no required build args.
COPY . .
# --- Build identifier -----------------------------------------------------
# Detect the commit id and whether the source has uncommitted tracked changes.
# Dirtiness: refresh the index first (avoids stat/timestamp mismatches), then
# `git diff-index --quiet HEAD --ignore-cr-line-endings` — exit 0 = clean,
# 1 = dirty, ignores untracked files (build artifacts, .venv, instance/, etc.
# never count), and tolerates CRLF/LF differences so line-ending churn on
# e.g. Windows never marks a clean checkout dirty. Explicit build args
# override the detection so
# `docker build --build-arg COMMIT_ID=... --build-arg COMMIT_DIRTY=...` still
# works and non-git contexts can be stamped manually.
# NEVER add `set -e` back: with it, any nonzero exit in this block (dirty tree
# detection returning 1 before the inner if swallows it, git missing/failing)
# aborts the whole build — that killed CI once with "exit code: 2".
ARG COMMIT_ID=""
ARG COMMIT_DIRTY=""
# (see the warning above: no `set -e`, every value has an explicit fallback)
RUN if [ -z "$COMMIT_ID" ]; then \
    COMMIT_ID=$(git log -1 --format=%h 2>/dev/null || echo unknown); \
fi; \
if [ -z "$COMMIT_DIRTY" ]; then \
    git update-index -q --refresh 2>/dev/null || true; \
    if git diff-index --quiet HEAD -- --ignore-cr-line-endings 2>/dev/null; then \
        COMMIT_DIRTY=0; \
    else \
        COMMIT_DIRTY=1; \
    fi; \
fi; \
printf 'export COMMIT_ID=%s\nexport COMMIT_DIRTY=%s\n' "$COMMIT_ID" "$COMMIT_DIRTY" > /build.env; \
. /build.env; \
echo "Build identifier: COMMIT_ID=${COMMIT_ID} COMMIT_DIRTY=${COMMIT_DIRTY}"
# Defaults so `docker inspect` shows the vars; the CMD below loads the real
# detected values from /build.env before starting the server.
ENV COMMIT_ID="" COMMIT_DIRTY=""
EXPOSE 8080
# Single worker on purpose: the SQLite database and the filesystem session
# cache are per-process (multiple workers would break flash messages between
# them). Log level info, not debug — debug logs every request at verbose level.
CMD ["/bin/sh", "-c", ". /build.env && exec gunicorn --log-file=- --capture-output --log-level=info --error-log=- --access-logfile=- --workers=1 --bind=0.0.0.0:8080 'app:create_app()'"]
