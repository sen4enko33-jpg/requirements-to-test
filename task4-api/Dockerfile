# The API of task 4 with the agent of task 3 and the corpus and search of task 2.
# Build context = the repository root:  docker compose build   (or: docker build -f task4-api/Dockerfile .)
# The search models and the Chroma index are made at build time, so the container starts without downloads and
# needs no volume for them. Secrets are never in the image: OPENROUTER_API_KEY and API_KEYS come from .env at run time.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# not root. The user exists before anything is written, so the models and the index are made by it and no
# `chown -R` is needed (a chown in a later layer would copy every file it touches into that layer)
RUN useradd --create-home --uid 10001 app && mkdir /app && chown app /app
WORKDIR /app

# dependencies first (as root, into the system site-packages): rebuilt only when a requirements file changes.
# requirements-image.txt = the search of task 2 without its ingestion libraries (pymupdf, lxml, ...)
# (copied outside /app: a folder that COPY makes as root would stay root's, and the app could not write in it)
COPY task4-api/requirements.txt task4-api/requirements-image.txt /tmp/req/
RUN pip install -r /tmp/req/requirements-image.txt && rm -rf /tmp/req

USER app
# the corpus and the search of task 2: download the embedding model and the reranker, build the index
COPY --chown=app task2-rag task2-rag
RUN cd task2-rag && python -m rag.retrieval.build

COPY --chown=app task3-agent task3-agent
COPY --chown=app task4-api task4-api
# one search over everything (the index + the extra documents of task 3): proves the image can answer;
# the folders of the state (the TMS volume, traces, the log of the MCP server) are made by the user that writes them
RUN cd task3-agent && python -c "from tools.corpus import Corpus; Corpus().warm_up(); print('search ready')" \
 && mkdir -p /app/task3-agent/data /app/task3-agent/traces /app/task4-api/traces
WORKDIR /app/task4-api

EXPOSE 8040
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8040/health', timeout=2)"
# --timeout-graceful-shutdown: on a stop, running background jobs get 20 s; after that they are cancelled and saved
# as interrupted (api/jobs.py). compose gives the container 30 s before it kills it.
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8040", "--timeout-graceful-shutdown", "20"]
