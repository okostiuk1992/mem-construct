FROM python:3.15.2-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    POETRY_NO_INTERACTION=1 \
    RUFF_NO_CACHE=true

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git make nodejs procps \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system user.name "Test" \
    && git config --system user.email "test@example.invalid" \
    && python -m pip install --no-cache-dir poetry==2.5.1

COPY .python-version pyproject.toml poetry.toml poetry.lock ./
COPY docs/pypi.md docs/
RUN test "$(python -c 'from platform import python_version; print(python_version())')" = "$(cat .python-version)" \
    && poetry check --lock \
    && poetry sync --with dev --no-root

COPY LICENSE ./
COPY skills/ skills/
COPY src/ src/
RUN poetry install --only-root

COPY Makefile ./
COPY tests/ tests/
COPY .memory/domains.json .memory/
RUN chmod 0644 .memory/domains.json
COPY macos/ macos/

ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/tmp \
    MYPY_CACHE_DIR=/tmp/mypy-cache
USER 1000:1000
# The container runs the tests in one process, as before the parallel run.
CMD ["make", "test", "JOBS=1"]
