# syntax=docker/dockerfile:1.6
#
# Multi-stage build. The builder compiles wheels; the runtime carries only what
# it needs to serve, which keeps the image small and its attack surface narrow.
#
# The knowledge-base index and the trained models are built at image build time
# rather than on first request: an operator opening the UI should get an answer,
# not a cold-start training run. Both are deterministic, so the image is
# reproducible.

# ---------------------------------------------------------------------------
FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install -r requirements.txt

COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN /opt/venv/bin/pip install --no-deps .

# ---------------------------------------------------------------------------
FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.title="nr-copilot" \
      org.opencontainers.image.description="5G NR AI troubleshooting copilot" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    NRC__SERVER__HOST=0.0.0.0 \
    NRC__SERVER__PORT=8080

# Runs as a non-root user: the container parses untrusted log files, so the
# process should not be able to write anywhere it does not need to.
RUN groupadd --system --gid 1001 copilot \
 && useradd --system --uid 1001 --gid copilot --create-home copilot

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=copilot:copilot src/ ./src/
COPY --chown=copilot:copilot configs/ ./configs/
COPY --chown=copilot:copilot knowledge_base/ ./knowledge_base/
COPY --chown=copilot:copilot scripts/ ./scripts/
COPY --chown=copilot:copilot pyproject.toml Makefile README.md ./

ENV PYTHONPATH=/app/src

# Build the index and train the models into the image. Both are deterministic
# (fixed seeds), so this does not make the build non-reproducible — it just
# moves the cost from first request to build time.
RUN mkdir -p data/artifacts data/uploads data/samples \
 && python -m nrcopilot.rag.index build \
 && python -m nrcopilot.ml.train \
 && chown -R copilot:copilot /app/data

USER copilot
EXPOSE 8080

# Checks the application's own health endpoint, which reports per-component
# status rather than merely whether the port is open.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "nrcopilot.api.app:app_instance", \
     "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]
