# syntax=docker/dockerfile:1.7
# One image, every role: `docker run <image> api|gateway|worker|db upgrade|...` (ADR-0002).

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------- builder
FROM python:${PYTHON_VERSION}-slim AS builder
ARG UV_VERSION=0.13.10
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /app

# Dependencies first: this layer is cached until pyproject.toml / uv.lock change.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# ---------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime
ARG VERSION=dev
LABEL org.opencontainers.image.title="neuronix" \
      org.opencontainers.image.description="Self-hosted AI model hosting and serving platform" \
      org.opencontainers.image.version="${VERSION}"

# Non-root, fixed UID so Kubernetes runAsUser / PSS policies can rely on it.
RUN groupadd --system --gid 10001 neuronix \
 && useradd --system --uid 10001 --gid neuronix --home-dir /app --shell /usr/sbin/nologin neuronix

WORKDIR /app
COPY --from=builder --chown=neuronix:neuronix /app/.venv /app/.venv
COPY --chown=neuronix:neuronix configs /app/configs

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NEURONIX_CONFIGS_DIR=/app/configs

USER 10001:10001
EXPOSE 8000 8080 9100
ENTRYPOINT ["neuronix"]
CMD ["--help"]
