# The gta-shorts watcher, poster and Claude bridge: Python, ffmpeg (yt-dlp needs
# it for ranged downloads) and Claude Code (the bridge runs `claude -p`).
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.11.3 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DISABLE_AUTOUPDATER=1

# Claude Code's native build, copied out of the installer's home so any user
# can run it (compose runs the containers as you). It logs in with
# CLAUDE_CODE_OAUTH_TOKEN from .env. A newer version: docker compose build
# --no-cache, then scripts/up.sh.
RUN curl -fsSL https://claude.ai/install.sh | bash \
    && cp -L /tmp/.local/bin/claude /usr/local/bin/claude \
    && rm -rf /tmp/.local /tmp/.claude /tmp/.claude.json /tmp/.cache \
    && claude --version \
    && rm -rf /tmp/.claude /tmp/.claude.json /tmp/.cache /tmp/cc-socks

WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

ENV PATH=/opt/venv/bin:$PATH
# config.toml and runs/ are mounted here (see docker-compose.yml).
WORKDIR /data
ENTRYPOINT ["gta-shorts", "-c", "/data/config.toml"]
CMD ["watch", "--quiet"]
