# Determinism is a property of the container, not of the host. This pins the
# browser build, the OS, the font set and the Python minor version, which is what
# lets `validate` claim byte-identical renders and mean it.
FROM mcr.microsoft.com/playwright/python:v1.65.3-noble@sha256:480ed4660a817474a498c4d4f8cd58871a6d4354e57aa048d8ed53c3f2cc17f6

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    TZ=UTC

WORKDIR /app

COPY pyproject.toml README.md DATA_CARD.md NOTICE ./
COPY src ./src
COPY baselines ./baselines
COPY datasets ./datasets
RUN pip install --no-cache-dir -e ".[dev,render,providers,clinical,sign]" \
    && python -c "import twinsight, playwright; print('twinsight ok')"

COPY tests ./tests

# Fail the build if the pinned browser is missing or the page can reach a network.
RUN python - <<'PY'
from pathlib import Path
from twinsight.generate.factory import make_base
from twinsight.render.browser import Renderer
spec = make_base("label_swap", 0, "light", "compact")
with Renderer() as r:
    dom = r.render(spec, Path("/tmp/smoke"), "smoke")
assert dom["blocked_requests"] == [], "page attempted a network request"
assert dom["viewport"] == {"w": 1280, "h": 720}, dom["viewport"]
print("smoke render ok")
PY

RUN python -m pytest -q

ENTRYPOINT ["python", "-m", "twinsight"]
CMD ["--help"]
