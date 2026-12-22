# Production packaging template for VNPT AI Hackathon 2026 — Track 2 (Round 2)
# NOTE: Never bake .env.team or any API key into this Docker image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /workspace

COPY pyproject.toml README.md THIRD_PARTY_LICENSES.md ./
COPY conflict_roi ./conflict_roi

RUN pip install --upgrade pip && \
    pip install --no-deps . || pip install .

# Runtime credentials (VNPTAI_API_KEY, VNPTAI_BASE_URL, VNPTAI_MODELS)
# are injected dynamically by BTC / track2 CLI at execution time.
CMD ["python3", "-c", "import conflict_roi; print('conflict_roi harness ready:', conflict_roi.__version__)"]
