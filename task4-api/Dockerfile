# The API of task 4 with the agent of task 3 and the corpus and search of task 2.
# Build context = the repository root:  docker compose build   (or: docker build -f task4-api/Dockerfile .)
# The search models and the Chroma index are made at build time, so the container starts without downloads and
# needs no volume for them. Secrets are never in the image: OPENROUTER_API_KEY and API_KEYS come from .env at run time.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# dependencies first: this layer is rebuilt only when a requirements file changes
COPY task2-rag/requirements.txt task2-rag/requirements.txt
COPY task3-agent/requirements.txt task3-agent/requirements.txt
COPY task4-api/requirements.txt task4-api/requirements.txt
RUN pip install -r task2-rag/requirements.txt -r task3-agent/requirements.txt -r task4-api/requirements.txt

# the corpus and the search of task 2: download the embedding model and the reranker, build the index
COPY task2-rag task2-rag
RUN cd task2-rag && python -m rag.retrieval.build

COPY task3-agent task3-agent
COPY task4-api task4-api
# one search over everything (the index + the extra documents of task 3): proves the image can answer
RUN cd task3-agent && python -c "from tools.corpus import Corpus; Corpus().warm_up(); print('search ready')"

# not root; it may write only its state: the TMS (a volume), traces, the logs of the MCP server, the index (SQLite)
RUN useradd --create-home --uid 10001 app \
 && mkdir -p task3-agent/data task3-agent/traces task4-api/traces \
 && chown -R app task3-agent/data task3-agent/traces task4-api/traces task2-rag/rag/data/chroma task2-rag/rag/.cache
USER app
WORKDIR /app/task4-api

EXPOSE 8040
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8040/health', timeout=2)"
# --timeout-graceful-shutdown: on a stop, running background jobs get 20 s; after that they are cancelled and saved
# as interrupted (api/jobs.py). compose gives the container 30 s before it kills it.
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8040", "--timeout-graceful-shutdown", "20"]
