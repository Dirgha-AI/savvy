# TwinSight Harbor pilot task environment.
#
# Deterministic and offline: no browser, no network installs at build or run time,
# no model calls. The verifier (tests/verify.py) is Python-stdlib only.
# Base image is pinned by exact Python patch tag; replace with a digest pin
# (python:3.11.11-slim-bookworm@sha256:...) once the Kaggle runner/FDE confirms
# the current digest for the target architecture.
FROM python:3.11.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC

WORKDIR /app

# Agent-visible inputs only. Expected answers live in tests/ and are never
# copied into the agent environment.
COPY app/ /app/
