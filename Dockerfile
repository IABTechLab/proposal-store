FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.8.4 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY examples ./examples
COPY deploy ./deploy
RUN uv sync --frozen --no-dev
# Cloud Run ignores VOLUME, so the directory must exist in the image for SQLite to create its file.
RUN mkdir -p /data
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PROPOSAL_STORE_DB_PATH=/data/proposal-store.db
VOLUME /data
EXPOSE 8400
# Seeds an empty store, registers STORE_OPERATOR_KEY / STORE_BUYER_KEY if set, serves on $PORT.
CMD ["python", "deploy/serve.py"]
