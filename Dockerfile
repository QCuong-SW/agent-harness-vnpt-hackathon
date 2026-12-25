# Official Round 2 (Private Test) Dockerfile for Team `conflict rồi` (Quang Cường)
# Compliant with Submission Guideline v1.0 (Section 5):
# - linux/amd64, Python 3.12, harbor==0.27.0, WORKDIR /harness, uid 65534 readable, no VOLUME, no secrets.
FROM --platform=linux/amd64 python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /harness
COPY conflict_roi /harness/conflict_roi
RUN find /harness/conflict_roi -type d -name '__pycache__' -exec rm -rf {} + && chmod -R a+rX /harness
