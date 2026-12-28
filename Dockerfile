# The control API (FastAPI). It covers the PM and Design stages and the audit/trace endpoints; the
# delivery half (Engineering, CI, Review, Draft MR) runs from the `factory` CLI on a machine with
# Docker, because it starts sandbox containers. See README.md ("Run the API in Docker").
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Everything that ships is listed in pyproject.toml; .dockerignore keeps secrets (.env), tests,
# docs, the git history and local virtual environments out of the image.
# The policy files (policies/) must be present: the API refuses to start without them (fail closed).
COPY . .

RUN pip install .

# Unprivileged user; the API needs no write access to /app.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin factory
USER 10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "gtaf_factory.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
