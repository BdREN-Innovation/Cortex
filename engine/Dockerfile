# Crawls, indexes and answers. compose.yaml runs it; see "Deploy" in ../README.md.
#
# Holds no keys and no models: embeddings and answers come from the services in .env.

FROM ghcr.io/astral-sh/uv:0.12 AS uv

FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv

# Tesseract reads scans, English and Bangla. LibreOffice opens old .doc files.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-ben \
      libreoffice-writer libreoffice-calc libreoffice-impress \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app/engine
# Compiled now, because the user below may not write it: each command would do it again.
ENV PATH=/app/engine/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers \
    HF_HOME=/opt/huggingface

# Before the code, so that a change to the code does not install it all again.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-install-project --no-cache
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

COPY src ./src
RUN uv sync --locked --no-cache
COPY configs ./configs
COPY datasets ./datasets
COPY corpus ./corpus

# CUET's knowledge graph, from the committed pages and files.
RUN python -m engine.crawler.cuet --stage combine \
 && python -m engine.crawler.cuet --stage graph
# Cohere's tokenizer, which decides where a text is cut. Fetched now, so that a
# server needs no access to huggingface.co.
RUN python -c "from engine.knowledge import chunking as c; c._counter(c.tokenizer_for('embed-multilingual-v3.0'))"

RUN useradd --create-home --uid 1000 cortex \
 && mkdir -p data \
 && chown -R cortex:cortex data /opt/huggingface
USER cortex
VOLUME /app/engine/data

# The site list whose indexes are embedded through an API.
ENV CORTEX_SITES=configs/sites.api.yaml

ENTRYPOINT ["engine"]
CMD ["watch"]
