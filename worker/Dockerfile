# The IGI worker (WP4, WP5, WP8) for Cloud Run. Build from the repository root:
#   docker build -f worker/Dockerfile -t igi-worker .
# The package is installed in place: it reads contracts/ and config/ from the source tree.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
COPY config ./config
RUN pip install -e ".[worker]"

# Unprivileged user; the worker keeps no files.
RUN useradd --uid 10001 --no-create-home worker
USER worker

ENV PORT=8080
EXPOSE 8080
# One process, a few threads: Pub/Sub and the tick call it; long hashes must not block the tick.
# The request timeout matches the Cloud Run service's (900 s).
CMD ["sh", "-c", "exec gunicorn --bind :${PORT} --workers 1 --threads 4 --timeout 900 'igi_automaton.worker.app:create_app()'"]
