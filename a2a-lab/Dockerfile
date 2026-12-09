# One image for all three services; APP_MODULE picks which one runs (mcp_server, orders_agent or concierge_agent).
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY app ./app
ENV PATH="/srv/.venv/bin:$PATH" APP_MODULE=concierge_agent
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn app.${APP_MODULE}:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*'"]
