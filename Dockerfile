# The crawler as a container (screening-engine deployment/risk360). It runs `crawl-due` on a
# loop and writes release bundles to a volume the engine's importer reads: the crawler never
# reaches the engine's database. CRAWLER_REVISION records the commit the image was built from
# in every release manifest (a container has no git checkout).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ARG CRAWLER_REVISION
RUN test -n "$CRAWLER_REVISION" || { echo "build with --build-arg CRAWLER_REVISION=$(git rev-parse HEAD)" >&2; exit 1; }
RUN groupadd --system --gid 10001 crawler && useradd --system --uid 10001 --gid crawler --home-dir /nonexistent --shell /usr/sbin/nologin crawler
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CRAWLER_REVISION=${CRAWLER_REVISION}
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src src
COPY datasets datasets
COPY schemas schemas
# Editable install: the crawler finds its datasets and schemas relative to its own source tree.
RUN pip install --no-cache-dir --default-timeout=120 --retries 10 -e . && chmod -R a+rX /app
USER 10001:10001
RUN screening-crawler list-sources > /dev/null
ENTRYPOINT ["screening-crawler"]
CMD ["--help"]
