ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.10.7
ARG PYTHON_IMAGE=python:3.12-slim-trixie
FROM ${UV_IMAGE} AS uv
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/image-editor
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --no-cache

FROM ${PYTHON_IMAGE}
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        imagemagick-7.q16 libmagickcore-7.q16-10-extra fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /workspace
COPY --from=build /opt/image-editor/.venv /opt/image-editor/.venv
COPY scripts/smoke_mcp.py /opt/image-editor/scripts/smoke_mcp.py
ENV PATH="/opt/image-editor/.venv/bin:${PATH}" \
    HOME="/tmp" \
    PYTHONDONTWRITEBYTECODE="1" \
    IMAGE_EDITOR_PSD_BACKEND="portable"
WORKDIR /workspace
USER 65534:65534
CMD ["/opt/image-editor/.venv/bin/image-editor-mcp", "--managed-workspace", "/workspace"]
