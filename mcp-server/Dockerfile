FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt pyproject.toml ./
COPY onchain_mcp ./onchain_mcp
COPY abi ./abi
COPY pinned-allowlist.json ./pinned-allowlist.json

RUN pip install --no-cache-dir -r requirements.txt uvicorn \
    && pip install --no-cache-dir --no-deps .

ENV ONCHAIN_MCP_NETWORK=base-sepolia
ENV ONCHAIN_MCP_HTTP_PUBLIC=1
ENV ONCHAIN_MCP_HTTP_HOST=0.0.0.0
ENV ONCHAIN_MCP_HTTP_ALLOWED_HOSTS=localhost,127.0.0.1,container
ENV PORT=8080

EXPOSE 8080
USER nobody
CMD ["python", "-m", "onchain_mcp.server", "--http", "--host", "0.0.0.0", "--port", "8080"]
