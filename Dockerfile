FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers UV_HTTP_TIMEOUT=180
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN pip install --no-cache-dir uv==0.10.4 && uv sync --locked --no-cache
ENV PATH="/app/.venv/bin:${PATH}"
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get -o Acquire::Retries=3 -o Acquire::https::Timeout=180 install -y --no-install-recommends \
    openjdk-17-jre-headless libreoffice-writer libreoffice-impress libreoffice-calc \
    antiword imagemagick libmagickcore-6.q16-6-extra librsvg2-bin libseccomp2 \
    fonts-liberation fonts-wqy-zenhei && rm -rf /var/lib/apt/lists/*
RUN python -m playwright install-deps webkit && rm -rf /var/lib/apt/lists/*
RUN PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT=180000 python -m playwright install webkit \
    && useradd --create-home docreader

COPY app ./app
COPY scripts ./scripts
COPY docreader ./docreader
COPY main.py LICENSE ./
USER docreader
ENV DOCREADER_HOST=0.0.0.0
EXPOSE 8000
ENTRYPOINT ["python", "-m", "docreader.container_entrypoint"]
CMD ["python", "main.py"]
